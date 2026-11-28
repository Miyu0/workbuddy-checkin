"""WorkBuddy 成长计划 · 云端自动签到 + token 自动续期（真正的长期免维护）。

原理：
  1. 用 refreshToken 调官方刷新接口，拿到新的 accessToken + 新的 refreshToken（轮换）
  2. 用新 accessToken 调签到接口
  3. 把新的 refreshToken 写回 GitHub Secret，形成"永动链"
  4. 每次刷新后旧 token 立即失效，因此无需担心 token 过期

只要你不主动在客户端退出登录 / 改密码，这条链会一直续下去。
纯 Python 标准库，零第三方依赖。token 全程不打印、不落盘。
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = "https://copilot.tencent.com"
OWNER = os.environ.get("GH_OWNER", "").strip()
REPO = os.environ.get("GH_REPO", "").strip()
GH_TOKEN = os.environ.get("GH_PAT", "").strip()          # 仅用于写回 Secret
REFRESH_TOKEN = os.environ.get("WORKBUDDY_REFRESH_TOKEN", "").strip()
UID = os.environ.get("WORKBUDDY_UID", "").strip()
DOMAIN = os.environ.get("WORKBUDDY_DOMAIN", "copilot.tencent.com").strip()
SECRET_NAME = "WORKBUDDY_REFRESH_TOKEN"


def log(msg):
    print(msg, flush=True)


def post(url, headers, payload=None, retries=(0, 5, 15)):
    body = json.dumps(payload or {}).encode("utf-8")
    last = None
    for delay in retries:
        if delay:
            time.sleep(delay)
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"raw": raw[:200]}
            if e.code in (400, 401, 403):
                return e.code, parsed
            last = (e.code, parsed)
        except Exception as e:
            last = (0, {"error": str(e)[:160]})
    return last or (0, {"error": "no response"})


def refresh(rt):
    """用 refreshToken 换新的 accessToken + refreshToken"""
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Refresh-Token": rt,
        "X-Auth-Refresh-Source": "plugin",
        "X-Domain": DOMAIN,
        "X-User-Id": UID,
        "User-Agent": "WorkBuddy",
    }
    code, body = post(API + "/v2/plugin/auth/token/refresh", headers)
    data = (body or {}).get("data") or {}
    if code == 200 and (body or {}).get("code") == 0 and data.get("accessToken"):
        return data, None
    return None, f"刷新失败 HTTP {code} code={(body or {}).get('code')} msg={(body or {}).get('msg', '')[:80]}"


def checkin(at):
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": "Bearer " + at,
        "X-User-Id": UID,
        "X-Domain": DOMAIN,
        "User-Agent": "WorkBuddy",
    }
    # 先查状态
    _, st = post(API + "/v2/billing/meter/checkin-activity-status", headers)
    st = (st or {}).get("data") or {}
    if st.get("today_checked_in"):
        return "already", st
    # 再签到
    code, body = post(API + "/v2/billing/meter/daily-checkin", headers)
    data = (body or {}).get("data") or {}
    if code == 200 and ((body or {}).get("code") == 0 or data.get("credit")):
        _, st2 = post(API + "/v2/billing/meter/checkin-activity-status", headers)
        return "ok", (st2 or {}).get("data") or {}
    if (body or {}).get("code") == 10001 or code == 400:
        return "already", st
    return f"fail HTTP {code} {(body or {}).get('msg', '')[:80]}", {}


def save_secret(new_rt):
    """把轮换后的 refreshToken 写回 GitHub Secret（libsodium sealed box）"""
    if not (GH_TOKEN and OWNER and REPO):
        log("::warning::未配置 GH_PAT/GH_OWNER/GH_REPO，新 refreshToken 未写回；下次运行会失败！")
        return False
    try:
        from nacl import encoding, public
    except ImportError:
        log("::error::缺少 PyNaCl，无法写回 Secret。请在 workflow 中 pip install pynacl")
        return False
    headers = {
        "Authorization": "Bearer " + GH_TOKEN,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "workbuddy-auto-signin",
    }
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{OWNER}/{REPO}/actions/secrets/public-key",
            headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            key = json.loads(resp.read().decode())
        pub = public.PublicKey(key["key"].encode(), encoding.Base64Encoder)
        enc = base64.b64encode(public.SealedBox(pub).encrypt(new_rt.encode())).decode()
        payload = json.dumps({"encrypted_value": enc, "key_id": key["key_id"]}).encode()
        req = urllib.request.Request(
            f"https://api.github.com/repos/{OWNER}/{REPO}/actions/secrets/{SECRET_NAME}",
            data=payload, headers={**headers, "Content-Type": "application/json"}, method="PUT")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        log("OK: refreshToken 已自动轮换并写回 Secret")
        return True
    except Exception as e:
        log(f"::error::写回 Secret 失败: {type(e).__name__} {str(e)[:120]}")
        return False


def main():
    if not REFRESH_TOKEN or not UID:
        log("::error::缺少 WORKBUDDY_REFRESH_TOKEN 或 WORKBUDDY_UID，请检查 Secrets")
        return 2

    data, err = refresh(REFRESH_TOKEN)
    if err:
        log("::error::" + err)
        log("::error::refreshToken 已失效，请在本地重新运行 export_refresh_token.py 提取并更新 Secret")
        return 3
    log("OK: token 刷新成功")

    result, st = checkin(data["accessToken"])
    if result == "ok":
        log(f"签到成功：+100 积分；连续 {st.get('streak_days', 0)} 天，累计 {st.get('total_credits', 0)} 积分")
    elif result == "already":
        log(f"今日已签到，跳过。连续 {st.get('streak_days', 0)} 天，累计 {st.get('total_credits', 0)} 积分")
    else:
        log("::warning::" + result)

    # 成长中心：领旅行礼物、派 Buddy、领任务奖、接任务
    try:
        import growth
        growth_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": "Bearer " + data["accessToken"],
            "X-User-Id": UID,
            "X-Domain": DOMAIN,
            "User-Agent": "WorkBuddy",
        }
        report, extra, auth_failed = growth.run_growth(growth_headers)
        log("成长中心：" + report + (f"（额外 +{extra} 积分）" if extra else ""))
        if auth_failed:
            log("::warning::成长中心认证失败，签到本身不受影响")
    except Exception as e:
        log(f"::warning::成长中心模块异常（{type(e).__name__}），签到不受影响")

    new_rt = data.get("refreshToken")
    if new_rt and new_rt != REFRESH_TOKEN:
        if not save_secret(new_rt):
            return 4
    else:
        log("提示: refreshToken 未变化，无需写回")
    return 0


if __name__ == "__main__":
    sys.exit(main())
