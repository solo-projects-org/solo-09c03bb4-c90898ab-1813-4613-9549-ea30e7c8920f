"""端到端 API 测试（FastAPI TestClient + 临时 SQLite）。"""

from __future__ import annotations

from .conftest import LOCO, POS, T1, T2, T3, T4, WS, WS2


def _order_payload(n, ws=WS, pos=POS, loco=LOCO, loaded=T1, unloaded=T2):
    p = {
        "order_no": f"MO-{n:04d}",
        "locomotive": loco,
        "wheel_pos": pos,
        "wheelset_id": ws,
        "loaded_at": loaded,
        "unloaded_at": unloaded,
    }
    if unloaded is None:
        p.pop("unloaded_at")
    return p


def test_full_workflow(client):
    # 1) 空库健康检查
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["ledger_version"] == 0

    # 2) 补读数
    for ts, km in ((T1, 1000.0), (T2, 1520.5), (T3, 1520.5), (T4, 1700.0)):
        r = client.put("/readings", json={"locomotive": LOCO, "read_at": ts, "km": km})
        assert r.status_code == 200, r.text
        assert r.json()["read_at"] == ts

    # 3) 装车单整批替换（同一轮对两段首尾相接）
    batch = {"orders": [
        _order_payload(1, loaded=T1, unloaded=T2),
        _order_payload(2, loaded=T2, unloaded=T4),
    ]}
    r = client.put("/orders/batch", json=batch)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["replaced_orders"] == 2
    assert body["ledger_version"] == 1

    # 4) 查轮对台账：520.5 + 179.5 = 700，无待核
    r = client.get(f"/wheelsets/{WS}/history")
    assert r.status_code == 200
    hist = r.json()
    assert hist["record_count"] == 2
    assert hist["confirmed_km_total"] == 700.0
    assert hist["pending_count"] == 0
    assert hist["ledger_version"] == 1

    # 5) 更正一笔读数后，公里即时变化，版本号不变（读数不触发台账版本）
    r = client.put("/readings", json={"locomotive": LOCO, "read_at": T1, "km": 1100.0})
    assert r.status_code == 200
    r = client.get(f"/wheelsets/{WS}/history")
    hist = r.json()
    assert hist["confirmed_km_total"] == 600.0
    assert hist["ledger_version"] == 1

    # 6) 机车读数列表
    r = client.get(f"/locomotives/{LOCO}/readings")
    assert r.status_code == 200
    assert [x["km"] for x in r.json()] == [1100.0, 1520.5, 1520.5, 1700.0]


def test_missing_readings_and_regression_via_api(client):
    client.put("/readings", json={"locomotive": LOCO, "read_at": T1, "km": 2000.0})
    client.put("/readings", json={"locomotive": LOCO, "read_at": T2, "km": 1980.0})
    r = client.put("/orders/batch", json={"orders": [_order_payload(1)]})
    assert r.status_code == 200

    r = client.get(f"/wheelsets/{WS}/history")
    hist = r.json()
    assert hist["pending_count"] == 1
    assert hist["pending_items"][0]["reason"] == "km_regression"
    assert hist["confirmed_km_total"] == -20.0

    # 删掉卸车端读数 -> 变成缺卸车端待核
    # （无删除接口，直接换成装车时刻同值模拟缺数：改为缺数用另一轮对查询更直观）
    r = client.put("/orders/batch", json={"orders": [
        _order_payload(1, unloaded=T3),
    ]})
    assert r.status_code == 200
    hist = client.get(f"/wheelsets/{WS}/history").json()
    assert hist["pending_count"] == 1
    assert hist["pending_items"][0]["reason"] == "missing_unloaded_reading"
    assert hist["confirmed_km_total"] == 0.0


def test_overlap_batch_rejected_ledger_kept(client):
    ok = client.put("/orders/batch", json={"orders": [_order_payload(1)]})
    assert ok.status_code == 200

    bad = {"orders": [
        _order_payload(1, loaded=T1, unloaded=T3),
        _order_payload(2, loaded=T2, unloaded=T4),
    ]}
    r = client.put("/orders/batch", json=bad)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "violations" in detail and detail["violations"]

    # 原台账完好
    hist = client.get(f"/wheelsets/{WS}/history").json()
    assert hist["record_count"] == 1
    assert hist["records"][0]["order_no"] == "MO-0001"
    assert client.get("/health").json()["order_count"] == 1


def test_validation_errors(client):
    # 缺时区
    r = client.put(
        "/readings",
        json={"locomotive": LOCO, "read_at": "2026-01-01T08:00:00", "km": 1.0},
    )
    assert r.status_code == 422

    # 负公里
    r = client.put(
        "/readings",
        json={"locomotive": LOCO, "read_at": T1, "km": -1},
    )
    assert r.status_code == 422

    # 卸车早于装车
    r = client.put("/orders/batch", json={"orders": [
        _order_payload(1, loaded=T2, unloaded=T1)
    ]})
    assert r.status_code == 422

    # 批次内单号重复
    r = client.put("/orders/batch", json={"orders": [
        _order_payload(1),
        _order_payload(1, ws=WS2),
    ]})
    assert r.status_code == 422

    # 多余字段
    r = client.put(
        "/readings",
        json={"locomotive": LOCO, "read_at": T1, "km": 1.0, "bogus": 1},
    )
    assert r.status_code == 422


def test_unknown_wheelset_returns_empty(client):
    r = client.get("/wheelsets/NOPE/history")
    assert r.status_code == 200
    body = r.json()
    assert body["record_count"] == 0
    assert body["records"] == []
    assert body["confirmed_km_total"] == 0.0


def test_timezone_offset_normalized(client):
    r = client.put(
        "/readings",
        json={"locomotive": LOCO, "read_at": "2026-01-01T16:00:00+08:00", "km": 42.0},
    )
    assert r.status_code == 200
    assert r.json()["read_at"] == T1


def test_subsecond_touching_accepted_via_api(client):
    # 误拒回归：前一单整秒卸车、后一单同秒稍晚装车，实际不重叠，必须 200
    r = client.put("/orders/batch", json={"orders": [
        _order_payload(1, loaded=T1, unloaded=T2),
        _order_payload(2, loaded="2026-01-03T08:00:00.500000Z", unloaded=T3),
    ]})
    assert r.status_code == 200, r.text
    assert r.json()["replaced_orders"] == 2


def test_subsecond_real_overlap_rejected_via_api(client):
    # 漏判回归：后一单整秒装车、前一单同秒稍晚才卸车，实际重叠 0.7s，必须 409
    ok = client.put("/orders/batch", json={"orders": [_order_payload(1)]})
    assert ok.status_code == 200
    r = client.put("/orders/batch", json={"orders": [
        _order_payload(1, loaded=T1, unloaded="2026-01-03T08:00:00.700000Z"),
        _order_payload(2, loaded=T2, unloaded=T3),
    ]})
    assert r.status_code == 409
    violations = r.json()["detail"]["violations"]
    assert any("MO-0001" in v and "MO-0002" in v for v in violations)
    # 失败沿用原台账
    hist = client.get(f"/wheelsets/{WS}/history").json()
    assert [rec["order_no"] for rec in hist["records"]] == ["MO-0001"]


def test_legacy_db_upgrade_conflict_via_api(client, tmp_db):
    # 旧库漏判单（紧凑格式直写），升级后：原单保留、冲突双方列出、
    # 冲突单暂缓计里程、正常单照常计入，API 时间格式照旧
    from app import db
    from .conftest import insert_order_stored, insert_reading_stored

    insert_order_stored(tmp_db, "MO-9001", LOCO, POS, WS,
                        "2026-02-01T08:00:00Z", "2026-02-03T10:00:00.700000Z")
    insert_order_stored(tmp_db, "MO-9002", LOCO, POS, WS,
                        "2026-02-03T10:00:00Z", "2026-02-05T10:00:00Z")
    insert_order_stored(tmp_db, "MO-9003", LOCO, POS, WS,
                        "2026-02-06T08:00:00Z", "2026-02-08T08:00:00Z")
    for ts, km in (("2026-02-01T08:00:00Z", 5000.0),
                   ("2026-02-03T10:00:00Z", 5799.3),
                   ("2026-02-03T10:00:00.700000Z", 5800.0),
                   ("2026-02-05T10:00:00Z", 6400.0),
                   ("2026-02-06T08:00:00Z", 6400.0),
                   ("2026-02-08T08:00:00Z", 6700.0)):
        insert_reading_stored(tmp_db, LOCO, ts, km)
    db.init_db(tmp_db)  # 模拟服务重启时的升级迁移

    r = client.get(f"/wheelsets/{WS}/history")
    assert r.status_code == 200
    hist = r.json()
    assert [(c["order_no"], c["other_order_no"]) for c in hist["conflicts"]] == [
        ("MO-9001", "MO-9002")
    ]
    assert hist["confirmed_km_total"] == 300.0  # 仅 MO-9003 计入
    by_no = {rec["order_no"]: rec for rec in hist["records"]}
    assert by_no["MO-9001"]["pending"] == ["interval_conflict"]
    assert by_no["MO-9002"]["pending"] == ["interval_conflict"]
    assert by_no["MO-9003"]["pending"] == []
    # API 时间格式照旧：整秒不带小数，亚秒带 6 位微秒
    assert by_no["MO-9001"]["unloaded_at"] == "2026-02-03T10:00:00.700000Z"
    assert by_no["MO-9002"]["loaded_at"] == "2026-02-03T10:00:00Z"

    # 旧读数仍按原时刻更正；读数列表按实际时间排序
    r = client.put("/readings", json={
        "locomotive": LOCO, "read_at": "2026-02-01T08:00:00Z", "km": 5001.0})
    assert r.status_code == 200
    assert r.json()["read_at"] == "2026-02-01T08:00:00Z"
    readings = client.get(f"/locomotives/{LOCO}/readings").json()
    assert [x["read_at"] for x in readings] == [
        "2026-02-01T08:00:00Z",
        "2026-02-03T10:00:00Z",
        "2026-02-03T10:00:00.700000Z",
        "2026-02-05T10:00:00Z",
        "2026-02-06T08:00:00Z",
        "2026-02-08T08:00:00Z",
    ]
    # 更正即时反映（MO-9001 装车端 5000 -> 5001，差值 799；仍因冲突暂缓计入）
    hist = client.get(f"/wheelsets/{WS}/history").json()
    assert {rec["order_no"]: rec["km"] for rec in hist["records"]}["MO-9001"] == 799.0
    assert hist["confirmed_km_total"] == 300.0
