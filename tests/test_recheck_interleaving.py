"""GET /approvals 修复的交错场景回归测试。

覆盖任务要求的四条保证：

1. 一次清单查询按同一时点的核准单 + 许可快照复核，两张同馆/同图/同展期
   的单不会因为查询途中作废许可而一张 valid、一张 invalid；
2. 快照读在 SQLite 事务内成立，后提交的补录/作废不会渗入本次查询；
3. 清单查询与凭单号查询在状态改变时都把 status 与 last_checked_at
   一并写回；
4. 乐观锁写回：已被更新的查询按新账改写后，较早的旧结果查询不能
   用旧状态盖回去；真实多线程交错下，双胞胎单在每份清单响应中结论
   一致，停止写入后最终状态与当前许可复核收敛一致。
"""
from __future__ import annotations

import threading
import time
from datetime import date

import app.main as main_mod
from app.scheduling import SlotChoice, find_gaps_for_plan


WINDOW_START = "2026-12-10"
WINDOW_END = "2026-12-12"  # 3 天展期，开幕日固定 12-10


def _add_license(client, gallery="g1", image="p1",
                 start=WINDOW_START, end=WINDOW_END):
    resp = client.post(
        "/licenses",
        json={"gallery_id": gallery, "image_id": image,
              "start_date": start, "end_date": end},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _twin_payload():
    return {
        "gallery_ids": ["g1"],
        "slots": [
            {"slot_id": "wall-a", "preferred_image_id": "p1",
             "backup_image_id": "b1"},
        ],
        "duration_days": 3,
        "opening_range_start": WINDOW_START,
        "opening_range_end": WINDOW_START,
    }


def _create_twins(client):
    p1_id = _add_license(client)
    order_ids = []
    for _ in range(2):
        resp = client.post("/approvals", json=_twin_payload())
        assert resp.status_code == 201, resp.text
        order_ids.append(resp.json()["order_id"])
    return p1_id, order_ids


def _pair_signature(body, order_ids):
    """提取双胞胎单的 (status, 缺口) 签名，用于比较同一份清单内是否一致。"""
    wanted = set(order_ids)
    sig = []
    for item in body:
        if item["order_id"] in wanted:
            gaps = tuple(
                (issue["gallery_id"], issue["slot_id"], issue["image_id"],
                 tuple(issue["missing_dates"]))
                for issue in item["issues"]
            )
            sig.append((item["order_id"], item["status"], gaps))
    return sig


# ---------------------------------------------------------------------------
# 1. 确定性复现“清单复核途中作废许可”：旧代码会把双胞胎拆成 valid/invalid
# ---------------------------------------------------------------------------

def test_list_snapshot_keeps_identical_orders_consistent_during_void(
    client, monkeypatch
):
    p1_id, order_ids = _create_twins(client)
    repo = client.app.state.repo

    real_find_gaps = main_mod.find_gaps_for_plan
    state = {"void_injected": False}

    def hooked_find_gaps(*, gallery_ids, choices, opening_date, closing_date,
                          licenses):
        # 在第一单的缺口计算期间（清单循环之内），从另一条连接提交作废。
        # 新实现的整份清单共用同一个许可快照，因此这次作废不应改变本响应
        # 中任何一单的评估依据。
        if not state["void_injected"]:
            state["void_injected"] = True
            repo.void_license(p1_id)
        return real_find_gaps(
            gallery_ids=gallery_ids,
            choices=choices,
            opening_date=opening_date,
            closing_date=closing_date,
            licenses=licenses,
        )

    monkeypatch.setattr(main_mod, "find_gaps_for_plan", hooked_find_gaps)

    resp = client.get("/approvals")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    sig = _pair_signature(body, order_ids)
    assert len(sig) == 2
    # 同一响应内两张相同单结论必须完全一致，且都按快照中的齐全许可判 valid。
    assert all(status == "valid" for _, status, _ in sig), sig
    assert sig[0][1:] == sig[1][1:], sig

    # 快照之外，作废已入账：之后的新清单按新账应把两单一并判 invalid。
    monkeypatch.undo()
    refreshed = client.get("/approvals")
    assert refreshed.status_code == 200
    sig_after = _pair_signature(refreshed.json(), order_ids)
    assert len(sig_after) == 2
    expected_gaps = (("g1", "wall-a", "p1",
                      ("2026-12-10", "2026-12-11", "2026-12-12")),)
    for _, status, gaps in sig_after:
        assert status == "invalid"
        assert gaps == expected_gaps

    # 补录接续许可后，清单查询再次把两单一并恢复 valid。
    _add_license(client, start=WINDOW_START, end=WINDOW_END)
    recovered = client.get("/approvals")
    sig_recovered = _pair_signature(recovered.json(), order_ids)
    assert all(status == "valid" for _, status, _ in sig_recovered), sig_recovered
    assert all(gaps == () for _, _, gaps in sig_recovered)


# ---------------------------------------------------------------------------
# 2. 快照隔离：同一读事务内看不到事务开始后提交的许可变更
# ---------------------------------------------------------------------------

def test_read_snapshot_is_single_point_in_time(client):
    repo = client.app.state.repo
    _add_license(client)  # g1/p1 一段许可

    with repo._read_snapshot() as conn:
        count_before = conn.execute(
            "SELECT COUNT(*) AS n FROM licenses"
        ).fetchone()["n"]

        # 快照读期间，另一个写事务补录一段新许可并提交。
        repo.create_license(
            gallery_id="g1", image_id="p2",
            start=date(2026, 12, 10), end=date(2026, 12, 12),
        )

        count_inside = conn.execute(
            "SELECT COUNT(*) AS n FROM licenses"
        ).fetchone()["n"]
        assert count_inside == count_before  # 快照视图不被新提交改变

    # 快照结束后的新查询能看到已入账的新许可。
    rows = repo.list_licenses(include_voided=True)
    assert {row.image_id for row in rows} == {"p1", "p2"}


# ---------------------------------------------------------------------------
# 3. 清单查询同样要在状态变化时更新状态与复核时间
# ---------------------------------------------------------------------------

def test_list_endpoint_writes_status_and_checked_at_together(client):
    p1_id, order_ids = _create_twins(client)
    oid = order_ids[0]

    before = client.get(f"/approvals/{oid}").json()
    assert before["status"] == "valid"
    checked_before = before["last_checked_at"]

    # 作废唯一覆盖许可 -> 清单查询应在返回中给出 invalid，并刷新复核时间。
    assert client.post(f"/licenses/{p1_id}/void").status_code == 200
    listing = client.get("/approvals").json()
    item = next(i for i in listing if i["order_id"] == oid)
    assert item["status"] == "invalid"
    assert item["issues"][0]["missing_dates"] == [
        "2026-12-10", "2026-12-11", "2026-12-12"
    ]
    assert item["last_checked_at"] > checked_before

    # 数据库行的状态与复核时间确实一并落库。
    stored = client.app.state.repo.get_approval(oid)
    assert stored["status"] == "invalid"
    assert stored["last_checked_at"] == item["last_checked_at"]

    # 补录后再查清单 -> 恢复 valid，复核时间再次前进。
    _add_license(client)
    listing2 = client.get("/approvals").json()
    item2 = next(i for i in listing2 if i["order_id"] == oid)
    assert item2["status"] == "valid"
    assert item2["issues"] == []
    assert item2["last_checked_at"] > item["last_checked_at"]


# ---------------------------------------------------------------------------
# 4. 乐观锁：较早的旧结果写回必须被已按新账更新的行拒绝
# ---------------------------------------------------------------------------

def test_cas_writeback_rejects_stale_query_overwrite(client):
    _, order_ids = _create_twins(client)
    repo = client.app.state.repo
    oid = order_ids[0]

    v0 = repo.get_approval(oid)
    assert (v0["status"], v0["last_checked_at"]) == ("valid", v0["last_checked_at"])
    t0 = v0["last_checked_at"]

    # 较新的查询 Q_new 按“许可已作废”的新账把 valid -> invalid（版本 V1）。
    t1 = repo.compare_and_update_approval_status(
        oid, expected_status="valid", expected_checked_at=t0, status="invalid"
    )
    assert t1 is not None and t1 > t0

    # 更新的查询 Q_newer 按“补录完成”的最新账把 invalid -> valid（版本 V2）。
    t2 = repo.compare_and_update_approval_status(
        oid, expected_status="invalid", expected_checked_at=t1, status="valid"
    )
    assert t2 is not None and t2 > t1

    # 较早的查询 Q_old 仍持有快照版本 V0，试图把旧结论 invalid 盖回去。
    rejected = repo.compare_and_update_approval_status(
        oid, expected_status="valid", expected_checked_at=t0, status="invalid"
    )
    assert rejected is None  # 匹配 0 行：不得覆盖新账

    final = repo.get_approval(oid)
    assert final["status"] == "valid"
    assert final["last_checked_at"] == t2


# ---------------------------------------------------------------------------
# 5. 真实多线程交错：清单 / 凭单号查询 / 补录 / 作废同时进行
# ---------------------------------------------------------------------------

def test_concurrent_add_void_queries_twins_agree_and_converge(client):
    p1_id, order_ids = _create_twins(client)
    repo = client.app.state.repo
    deadline = time.monotonic() + 1.2
    errors: list[str] = []
    list_signatures: list[list] = []
    sig_lock = threading.Lock()

    def list_worker() -> None:
        while time.monotonic() < deadline:
            try:
                resp = client.get("/approvals")
                if resp.status_code != 200:
                    errors.append(f"list status {resp.status_code}: {resp.text}")
                    return
                sig = _pair_signature(resp.json(), order_ids)
                if len(sig) == 2:
                    with sig_lock:
                        list_signatures.append(sig)
                    # 核心不变量：同一份清单内双胞胎永远同结论。
                    if sig[0][1:] != sig[1][1:]:
                        errors.append(f"twin split in one list: {sig}")
                        return
            except Exception as exc:  # noqa: BLE001 - 收集后在主线程断言
                errors.append(f"list worker exc: {exc!r}")
                return

    def get_worker() -> None:
        idx = 0
        while time.monotonic() < deadline:
            oid = order_ids[idx % len(order_ids)]
            idx += 1
            try:
                resp = client.get(f"/approvals/{oid}")
                if resp.status_code != 200:
                    errors.append(f"get status {resp.status_code}: {resp.text}")
                    return
            except Exception as exc:  # noqa: BLE001
                errors.append(f"get worker exc: {exc!r}")
                return

    def add_worker() -> None:
        while time.monotonic() < deadline:
            try:
                _add_license(client)  # 反复补录完整覆盖段，只会增强覆盖
            except Exception as exc:  # noqa: BLE001
                errors.append(f"add worker exc: {exc!r}")
                return

    def void_worker() -> None:
        # 仅作废最初那条许可一次；此后补录的覆盖段仍在，世界状态可控。
        time.sleep(0.1)
        try:
            resp = client.post(f"/licenses/{p1_id}/void")
            if resp.status_code != 200:
                errors.append(f"void status {resp.status_code}: {resp.text}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"void worker exc: {exc!r}")

    threads = [
        threading.Thread(target=list_worker, name="list", daemon=True),
        threading.Thread(target=get_worker, name="get", daemon=True),
        threading.Thread(target=add_worker, name="add", daemon=True),
        threading.Thread(target=void_worker, name="void", daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive(), f"worker {thread.name} did not finish"

    assert not errors, errors
    assert list_signatures, "并发期间至少应完成一次清单查询"

    # 所有写入线程停止后，一次最终清单应把持久状态收敛到当前许可的复核结果。
    final_list = client.get("/approvals")
    assert final_list.status_code == 200
    final_by_id = {item["order_id"]: item for item in final_list.json()}

    orders, licenses = repo.load_recheck_view()
    assert len(orders) == 2
    for record in orders:
        oid = record["order_id"]
        plan = record["plan"]
        choices = [
            SlotChoice(
                slot_id=c["slot_id"], image_id=c["image_id"],
                used_backup=c["used_backup"],
            )
            for c in plan["choices"]
        ]
        opening = date.fromisoformat(plan["opening_date"])
        closing = date.fromisoformat(plan["closing_date"])
        issues = find_gaps_for_plan(
            gallery_ids=record["request"]["gallery_ids"],
            choices=choices,
            opening_date=opening,
            closing_date=closing,
            licenses=licenses,
        )
        expected_status = "invalid" if issues else "valid"
        stored = repo.get_approval(oid)
        assert stored["status"] == expected_status, (oid, stored["status"], issues)
        assert final_by_id[oid]["status"] == expected_status
