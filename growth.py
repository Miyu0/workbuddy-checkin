"""WorkBuddy 成长中心自动化：领旅行礼物、派 Buddy、领任务奖、接任务、连登兑换、补登。

由 auto_sign.py 调用（复用已刷新的 accessToken），也可独立运行。
所有写操作保持幂等/保守：已完成才领奖、未接单才接单、到达才领旅行礼物。
"""
import json
import time
import urllib.error
import urllib.request

API = "https://copilot.tencent.com"
BASE = API + "/v2/activity/growth"


def request(url, headers, method="GET", payload=None, timeout=25):
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, {"raw": raw[:200]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw[:200]}
    except Exception as e:
        return 0, {"error": str(e)[:120]}


def get(url, h):
    return request(url, h, "GET")


def post(url, h, payload=None):
    return request(url, h, "POST", payload or {})


def dig(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return default


def run_growth(headers):
    """返回 (汇报文本, 新增积分, 是否认证失败)"""
    parts = []
    gained = 0

    # 1. Buddy 旅行：到达就领礼物，空闲就派出去
    try:
        code, body = get(BASE + "/buddy/travel/status", headers)
        data = (body or {}).get("data") or {}
        state = data.get("state")
        limit = bool(data.get("daily_limit_reached"))
        if code == 200:
            if state == "arrived":
                cc, cb = post(BASE + "/buddy/travel/claim", headers, {"record_id": data.get("record_id")})
                if cc == 200 and ((cb or {}).get("code") == 0 or dig((cb or {}).get("data"), "reward_credit") is not None):
                    reward = dig((cb or {}).get("data"), "reward_credit") or 0
                    gained += reward
                    parts.append(f"领旅行礼物 +{reward} 积分")
                    state = "idle"
                else:
                    parts.append(f"领旅行礼物失败（HTTP {cc}）")
            if state == "idle" and not limit:
                _, cfg = get(BASE + "/buddy/travel/config", headers)
                locs = dig((cfg or {}).get("data"), "locations") or []
                if locs:
                    loc = locs[0]
                    dc, db = post(BASE + "/buddy/travel/depart", headers, {"location_id": loc.get("id")})
                    if dc == 200 and (db or {}).get("code") == 0:
                        hours = dig((db or {}).get("data"), "duration_hours")
                        parts.append(f"派 Buddy 去「{loc.get('name')}」（约 {hours} 小时后回）")
                    else:
                        parts.append(f"派 Buddy 失败：{(db or {}).get('msg', 'HTTP ' + str(dc))[:40]}")
            elif state == "idle":
                parts.append("今日旅行名额已用完")
            elif state == "traveling":
                parts.append(f"Buddy 旅行中（{dig(data.get('location'), 'name', '?')}）")
        elif code in (401, 403):
            return "认证失败", 0, True
        else:
            parts.append(f"查旅行状态失败（HTTP {code}）")
    except Exception as e:
        parts.append(f"旅行模块异常（{type(e).__name__}）")

    # 2. 任务：先批量接单，再领 completed 的奖
    try:
        tc, tb = get(BASE + "/tasks", headers)
        tasks = dig((tb or {}).get("data"), "tasks") or []
        titles = {t.get("task_code"): t.get("title", t.get("task_code")) for t in tasks}
        pending = [t.get("task_code") for t in tasks
                   if t.get("task_code") and not t.get("locked")
                   and t.get("accept_status") == "not_accepted"]
        for i in range(0, len(pending), 20):
            ac, ab = post(BASE + "/tasks/accept", headers, {"task_codes": pending[i:i + 20]})
            if ac == 200 and (ab or {}).get("code") == 0:
                results = dig((ab or {}).get("data"), "results") or []
                for r in results:
                    if r.get("status") == "ok":
                        parts.append(f"领取任务「{titles.get(r.get('task_code'), r.get('task_code'))}」")
                    else:
                        reason = r.get("message") or r.get("reason") or dig((ab or {}).get("data"), "msg") or "前置条件未满足"
                        parts.append(f"接任务「{titles.get(r.get('task_code'), '?')}」跳过：{str(reason)[:30]}")
            elif ac in (401, 403):
                return "认证失败", 0, True
            else:
                parts.append(f"批量接单失败（HTTP {ac}）")
        for t in tasks:
            if t.get("locked") or t.get("accept_status") != "completed":
                continue
            code_t = t.get("task_code")
            cc, cb = post(BASE + f"/tasks/{code_t}/claim", headers, {})
            data = (cb or {}).get("data") or {}
            if cc == 200 and (cb or {}).get("code") == 0 and not data.get("already_claimed"):
                gain = data.get("credit", t.get("reward_credit", 0)) or 0
                gained += gain
                parts.append(f"领任务奖「{titles.get(code_t, code_t)}」+{gain} 积分")
            elif cc == 200 and data.get("already_claimed"):
                parts.append(f"任务奖「{titles.get(code_t, code_t)}」已领过")
            else:
                parts.append(f"领任务奖「{titles.get(code_t, code_t)}」失败（HTTP {cc}）")
    except Exception as e:
        parts.append(f"任务模块异常（{type(e).__name__}）")

    # 3. 连登查询（只读展示）
    try:
        sc, sb = get(BASE + "/streak", headers)
        streak = dig((sb or {}).get("data"), "streak") or {}
        if streak:
            parts.append(f"连登 {streak.get('days', 0)} 天")
    except Exception:
        pass

    return "；".join(parts) if parts else "成长中心无待办", gained, False
