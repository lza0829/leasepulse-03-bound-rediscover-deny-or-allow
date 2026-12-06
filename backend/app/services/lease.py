from __future__ import annotations
from app.db import db
from app.services.common import add_seconds, ip_from_pool, now, row, rows

# 绑定态的权威口径：这几种态都算「在绑未到期」。
BOUND_STATES = ("绑定", "续租中", "将到期")


def log(conn, kind: str, detail: str) -> None:
    conn.execute("INSERT INTO events(kind, detail, at) VALUES (?,?,?)", (kind, detail, now()))


def policy(conn) -> dict:
    return row(conn.execute("SELECT * FROM policy WHERE id=1").fetchone())


def list_pools() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM pools ORDER BY id").fetchall())


def list_clients() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM clients ORDER BY id").fetchall())


def list_offers() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM offers ORDER BY id DESC").fetchall())


def list_leases() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM leases ORDER BY id DESC").fetchall())


def list_renewals() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM renewals ORDER BY id DESC").fetchall())


def list_naks() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM naks ORDER BY id DESC").fetchall())


def list_half() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM half_nego ORDER BY id DESC").fetchall())


def list_occupancy() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM occupancy ORDER BY ip").fetchall())


def list_events() -> list[dict]:
    with db() as conn:
        return rows(conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 80").fetchall())


def get_policy() -> dict:
    with db() as conn:
        return policy(conn)


def set_policy(fields: dict) -> dict:
    allowed = {
        "lease_sec", "t1_ratio", "t2_ratio", "early_renew", "sticky_ip", "conflict_probe",
        "stop_grant", "resolicit_gate",
    }
    vals = {k: v for k, v in fields.items() if k in allowed}
    if not vals:
        raise ValueError("无有效字段")
    if "resolicit_gate" in vals and vals["resolicit_gate"] not in ("拒绝", "允许"):
        raise ValueError("再索闸只认 拒绝 / 允许")
    sets = ", ".join(f"{k}=?" for k in vals)
    with db() as conn:
        conn.execute(f"UPDATE policy SET {sets} WHERE id=1", tuple(vals.values()))
        log(conn, "脉钉", str(vals))
        return policy(conn)


def _used_hosts(conn, pool_id: int) -> set[int]:
    used = set()
    for r in conn.execute(
        "SELECT ip FROM leases WHERE pool_id=? AND state IN ('绑定','续租中','将到期')",
        (pool_id,),
    ):
        used.add(int(r["ip"].rsplit(".", 1)[-1]))
    for r in conn.execute(
        "SELECT ip FROM offers WHERE pool_id=? AND state='待确认'",
        (pool_id,),
    ):
        used.add(int(r["ip"].rsplit(".", 1)[-1]))
    return used


def _pick_ip(conn, pool: dict, client: dict) -> str | None:
    pol = policy(conn)
    used = _used_hosts(conn, pool["id"])
    if pol.get("sticky_ip") == "是":
        last = row(
            conn.execute(
                "SELECT ip FROM leases WHERE client_id=? AND pool_id=? ORDER BY id DESC LIMIT 1",
                (client["id"], pool["id"]),
            ).fetchone()
        )
        if last:
            host = int(last["ip"].rsplit(".", 1)[-1])
            if host not in used and pool["start_host"] <= host <= pool["end_host"]:
                return last["ip"]
    for host in range(pool["start_host"], pool["end_host"] + 1):
        if host not in used:
            return ip_from_pool(pool["network"], host)
    return None


def _bound_lease(conn, client_id: int) -> dict | None:
    """同客户端在绑未到期租约。权威只认授址簿这一条。"""
    marks = ",".join("?" for _ in BOUND_STATES)
    return row(
        conn.execute(
            f"SELECT * FROM leases WHERE client_id=? AND state IN ({marks}) ORDER BY id DESC LIMIT 1",
            (client_id, *BOUND_STATES),
        ).fetchone()
    )


def _create_offer(conn, client: dict, pool: dict, ip: str, xid: str, origin: str) -> dict:
    """开 Offer + 半协商。初索与再索都只走这一处，避免两条口子各写各的。"""
    cur = conn.execute(
        "INSERT INTO offers(client_id, pool_id, ip, xid, state, origin, at) VALUES (?,?,?,?,?,?,?)",
        (client["id"], pool["id"], ip, xid, "待确认", origin, now()),
    )
    oid = cur.lastrowid
    conn.execute(
        "INSERT INTO half_nego(client_id, offer_id, stage, state, at) VALUES (?,?,?,?,?)",
        (client["id"], oid, "已Offer待Request", "进行中", now()),
    )
    return {"OfferID": oid, "IP": ip}


def _refuse(conn, client_id: int, reason: str, detail: str, gate: str | None = None) -> dict:
    conn.execute(
        "INSERT INTO naks(client_id, reason, at) VALUES (?,?,?)",
        (client_id, reason, now()),
    )
    log(conn, "拒授", f"client={client_id} {detail}")
    out = {"结果": "拒授", "说明": reason}
    if gate:
        out["再索闸"] = gate
    return out


def discover(client_id: int, xid: str) -> dict:
    with db() as conn:
        pol = policy(conn)
        client = row(conn.execute("SELECT * FROM clients WHERE id=?", (client_id,)).fetchone())
        if not client:
            raise ValueError("无此客户端")
        bound = _bound_lease(conn, client_id)

        # 在绑再索：闸是唯一权威，先于止授/选址判定，两档之外没有第三条路。
        if bound:
            gate = pol.get("resolicit_gate") or "拒绝"
            if gate == "拒绝":
                return _refuse(
                    conn,
                    client_id,
                    "在绑再索被拒：闸=拒绝",
                    f"lease={bound['id']} ip={bound['ip']} 须走续租鼓",
                    gate,
                )
            # gate == 允许：在此档内闸就是唯一权威，止授等其它脉钉不再改判，
            # 否则「允许却 Discover 一律失败」会让在绑再索账对不上。
            old_ip = bound["ip"]
            pool = row(conn.execute("SELECT * FROM pools WHERE id=?", (bound["pool_id"],)).fetchone())
            # 原绑定仍记在授址簿里，选址天然避开旧地址，开出的必是新 Offer。
            ip = _pick_ip(conn, pool, client)
            if not ip:
                return _refuse(conn, client_id, "池耗尽", "池耗尽", gate)
            offer = _create_offer(conn, client, pool, ip, xid, "再索")
            # 再协商不等于续租：授址簿与占用原封不动，只开新 Offer。
            log(conn, "再索", f"在绑再索→Offer {offer['IP']} lease={bound['id']} 原IP={old_ip} xid={xid}")
            return {
                "结果": "完成",
                "OfferID": offer["OfferID"],
                "IP": offer["IP"],
                "XID": xid,
                "再索闸": gate,
                "原绑定": {"租约ID": bound["id"], "IP": old_ip, "到期": bound["expire_at"]},
                "说明": "再协商出新 Offer；不续租，原绑定与占用保持",
            }

        # 未绑定：正常初索，闸不参与，证明不是全局禁索。
        if pol.get("stop_grant") == "是":
            return _refuse(conn, client_id, "止授中拒 Discover", "止授")
        pool_id = client["preferred_pool_id"] or 1
        pool = row(conn.execute("SELECT * FROM pools WHERE id=?", (pool_id,)).fetchone())
        ip = _pick_ip(conn, pool, client)
        if not ip:
            return _refuse(conn, client_id, "池耗尽", "池耗尽")
        if pol.get("conflict_probe") == "是":
            # demo: host ending with 9 treated as conflict
            if ip.endswith(".9"):
                conn.execute(
                    "INSERT OR REPLACE INTO occupancy(ip, lease_id, client_mac, state, at) VALUES (?,?,?,?,?)",
                    (ip, None, "冲突探测", "冲突", now()),
                )
                used = _used_hosts(conn, pool["id"])
                used.add(int(ip.rsplit(".", 1)[-1]))
                ip = None
                for host in range(pool["start_host"], pool["end_host"] + 1):
                    if host not in used:
                        ip = ip_from_pool(pool["network"], host)
                        break
                if not ip:
                    return {"结果": "拒授", "说明": "冲突后无空闲"}
        offer = _create_offer(conn, client, pool, ip, xid, "初索")
        log(conn, "索址", f"Discover→Offer {ip} xid={xid}")
        return {"结果": "完成", "OfferID": offer["OfferID"], "IP": ip, "XID": xid}


def request_ack(offer_id: int, requested_ip: str | None = None) -> dict:
    with db() as conn:
        pol = policy(conn)
        if pol.get("stop_grant") == "是":
            return {"结果": "拒授", "说明": "止授中"}
        off = row(conn.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone())
        if not off or off["state"] != "待确认":
            raise ValueError("无有效 Offer")
        # 开新租约前先记下此前的在绑租约，否则查到的会是自己刚插入的那条。
        prior = _bound_lease(conn, off["client_id"])
        if prior and off.get("origin") != "再索":
            # 客户端在索址期间已被别的事务绑上：初索 Offer 已过气，不许再拆出第二条绑定。
            conn.execute("UPDATE offers SET state='作废' WHERE id=?", (offer_id,))
            conn.execute(
                "UPDATE half_nego SET state='失败' WHERE offer_id=? AND state='进行中'",
                (offer_id,),
            )
            conn.execute(
                "INSERT INTO naks(client_id, reason, at) VALUES (?,?,?)",
                (off["client_id"], "客户端已有绑定，初索 Offer 作废", now()),
            )
            log(conn, "拒授", f"过气初索 offer={offer_id} 现有绑定 lease={prior['id']}")
            return {"结果": "拒授", "说明": "客户端已有绑定，初索 Offer 作废"}
        req_ip = requested_ip or off["ip"]
        if req_ip != off["ip"]:
            conn.execute(
                "INSERT INTO naks(client_id, reason, at) VALUES (?,?,?)",
                (off["client_id"], f"Request地址{req_ip}与Offer不符", now()),
            )
            conn.execute("UPDATE offers SET state='作废' WHERE id=?", (offer_id,))
            conn.execute(
                "UPDATE half_nego SET state='失败' WHERE offer_id=? AND state='进行中'",
                (offer_id,),
            )
            log(conn, "拒授", f"NAK offer={offer_id}")
            return {"结果": "拒授", "说明": "Request与Offer不符"}
        lease_sec = int(pol["lease_sec"])
        t1 = int(lease_sec * float(pol["t1_ratio"]))
        t2 = int(lease_sec * float(pol["t2_ratio"]))
        t0 = now()
        cur = conn.execute(
            """INSERT INTO leases(client_id, pool_id, ip, state, bound_at, t1_at, t2_at, expire_at, xid)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                off["client_id"],
                off["pool_id"],
                off["ip"],
                "绑定",
                t0,
                add_seconds(t0, t1),
                add_seconds(t0, t2),
                add_seconds(t0, lease_sec),
                off["xid"],
            ),
        )
        lid = cur.lastrowid
        client = row(conn.execute("SELECT * FROM clients WHERE id=?", (off["client_id"],)).fetchone())
        conn.execute(
            "INSERT OR REPLACE INTO occupancy(ip, lease_id, client_mac, state, at) VALUES (?,?,?,?,?)",
            (off["ip"], lid, client["mac"], "占用", t0),
        )
        conn.execute("UPDATE offers SET state='已Ack' WHERE id=?", (offer_id,))
        conn.execute(
            "UPDATE half_nego SET state='完成' WHERE offer_id=? AND state='进行中'",
            (offer_id,),
        )
        # 再索 Ack 是换号/换绑，不是续租：旧绑定回收，续租鼓里不留成功迹。
        if off.get("origin") == "再索" and prior and prior["id"] != lid:
            conn.execute("UPDATE leases SET state='已回收' WHERE id=?", (prior["id"],))
            conn.execute("DELETE FROM occupancy WHERE lease_id=?", (prior["id"],))
            log(
                conn,
                "再索",
                f"再索Ack 换号 lease={prior['id']}→{lid} {prior['ip']}→{off['ip']}（非续租）",
            )
        log(conn, "授址", f"Ack lease={lid} ip={off['ip']}")
        out = {"结果": "完成", "租约ID": lid, "IP": off["ip"]}
        if off.get("origin") == "再索":
            out["来源"] = "再索"
            out["说明"] = "再协商成交换号；续租鼓未被记成功"
            if prior and prior["id"] != lid:
                out["原租约ID"] = prior["id"]
        return out


def renew(lease_id: int, kind: str = "T1") -> dict:
    with db() as conn:
        pol = policy(conn)
        lease = row(conn.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone())
        if not lease or lease["state"] in ("已回收",):
            raise ValueError("无有效租约")
        if pol.get("early_renew") == "否" and kind == "提前":
            conn.execute(
                "INSERT INTO renewals(lease_id, kind, result, detail, at) VALUES (?,?,?,?,?)",
                (lease_id, kind, "拒绝", "禁止提前续租", now()),
            )
            log(conn, "续租", f"拒提前 lease={lease_id}")
            return {"结果": "拒绝", "说明": "禁止提前续租"}
        lease_sec = int(pol["lease_sec"])
        t1 = int(lease_sec * float(pol["t1_ratio"]))
        t2 = int(lease_sec * float(pol["t2_ratio"]))
        t0 = now()
        conn.execute(
            "UPDATE leases SET state='续租中', bound_at=?, t1_at=?, t2_at=?, expire_at=? WHERE id=?",
            (t0, add_seconds(t0, t1), add_seconds(t0, t2), add_seconds(t0, lease_sec), lease_id),
        )
        conn.execute(
            "UPDATE leases SET state='绑定' WHERE id=?",
            (lease_id,),
        )
        conn.execute(
            "INSERT INTO renewals(lease_id, kind, result, detail, at) VALUES (?,?,?,?,?)",
            (lease_id, kind, "成功", f"新到期 {add_seconds(t0, lease_sec)}", t0),
        )
        log(conn, "续租", f"lease={lease_id} kind={kind}")
        return {"结果": "完成", "租约ID": lease_id, "到期": add_seconds(t0, lease_sec)}


def expire_reclaim(lease_id: int) -> dict:
    with db() as conn:
        lease = row(conn.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone())
        if not lease:
            raise ValueError("无此租约")
        conn.execute("UPDATE leases SET state='已回收' WHERE id=?", (lease_id,))
        conn.execute("DELETE FROM occupancy WHERE lease_id=?", (lease_id,))
        log(conn, "回收", f"lease={lease_id} ip={lease['ip']}")
        return {"结果": "完成", "IP": lease["ip"]}


def abandon_half(half_id: int) -> dict:
    with db() as conn:
        h = row(conn.execute("SELECT * FROM half_nego WHERE id=?", (half_id,)).fetchone())
        if not h or h["state"] != "进行中":
            raise ValueError("无进行中半协商")
        if h["offer_id"]:
            conn.execute("UPDATE offers SET state='作废' WHERE id=?", (h["offer_id"],))
        conn.execute("UPDATE half_nego SET state='已放弃' WHERE id=?", (half_id,))
        log(conn, "半协商", f"放弃 half={half_id}")
        return {"结果": "完成"}


def list_resolicit_view() -> dict:
    """在绑再索闸的只读旁读：档位 + 每端的在绑再索落点。旁读不能代替索址单。"""
    with db() as conn:
        pol = policy(conn)
        gate = pol.get("resolicit_gate") or "拒绝"
        bound = rows(
            conn.execute(
                "SELECT l.client_id, l.id AS lease_id, l.ip, l.expire_at, c.hostname "
                "FROM leases l JOIN clients c ON c.id=l.client_id "
                "WHERE l.state IN ('绑定','续租中','将到期') ORDER BY l.id"
            ).fetchall()
        )
        return {"再索闸": gate, "在绑": bound}


def verify_snapshot() -> dict:
    with db() as conn:
        leases = rows(
            conn.execute(
                "SELECT id, ip, state, client_id FROM leases WHERE state IN ('绑定','续租中','将到期')"
            ).fetchall()
        )
        occ = rows(conn.execute("SELECT * FROM occupancy").fetchall())
        occ_ips = {o["ip"] for o in occ if o["state"] == "占用"}
        lease_ips = {l["ip"] for l in leases}
        return {
            "授址绑定数": len(leases),
            "占用数": len(occ_ips),
            "仅授址有": sorted(lease_ips - occ_ips),
            "仅占用有": sorted(occ_ips - lease_ips),
            "对齐": lease_ips == occ_ips,
        }
