"""Built UI colab/CU regression smoke. No actual account or GPU requests.

Run npm run build, then: python tests/browser_colab_connection.py
Optionally pass --chromium /path/to/chromium using Python Playwright.
"""
import argparse
import json
import mimetypes
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

from browser_smoke import CFG, COLAB, ROOT


def check(browser, mobile):
    size = {"width": 390 if mobile else 1440, "height": 844 if mobile else 900}
    ctx = browser.new_context(viewport=size)
    page = ctx.new_page()
    page.set_default_timeout(6000)
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    events = []
    wire_actions = []
    pending = []
    confirmations = []
    auth = False
    preferred = "T4"
    status = {**COLAB, "cuRemaining": 0, "state": "error", "gpuTier": "A100_40G"}
    headers = {
        "Access-Control-Allow-Origin": "http://localhost:4173",
        "Access-Control-Allow-Headers": "content-type",
        "Access-Control-Allow-Methods": "GET, POST, PATCH, OPTIONS",
    }

    def fulfill(route, data=None, code=200):
        route.fulfill(status=code, headers=headers, json=data)

    def route_request(route):
        nonlocal auth, preferred
        url = urlparse(route.request.url)
        if url.hostname == "localhost" and url.port == 4173:
            file = (ROOT / "dist" / url.path.lstrip("/")).resolve()
            assert file.is_relative_to(ROOT / "dist")
            file = (file / "index.html") if file.is_dir() else file
            if file.is_file():
                route.fulfill(body=file.read_bytes(), content_type=mimetypes.guess_type(file.name)[0])
            else:
                route.fulfill(status=404, body="")
            return
        assert url.hostname == "127.0.0.1" and url.port == 8765, route.request.url
        path = url.path.removeprefix("/api/v1/")
        method = route.request.method
        if method == "OPTIONS":
            fulfill(route)
            return
        data = route.request.post_data_json if route.request.post_data else None
        if path == "auth/login":
            auth = True
        if path in ("auth/status", "auth/login"):
            fulfill(route, {"authenticated": auth, "adcAvailable": True, "driveMounted": False,
                            "authMethod": "adc", "email": "a***@example.invalid"})
        elif path == "config":
            if method == "PATCH":
                preferred = data["preferredGpuTier"]
            fulfill(route, {**CFG, "preferredGpuTier": preferred})
        elif path == "colab/status":
            fulfill(route, status)
        elif path == "colab/connect":
            # Hold back server acceptance until after the user clicks cancel.
            pending.append(route)
        elif path == "colab/drive-confirm":
            confirmations.append(data)
            assert data["promptId"] == status.pop("drivePromptId")
            route.fulfill(status=204, headers=headers)
        elif path == "colab/disconnect":
            status.update(state="disconnected")
            fulfill(route, status)
        else:
            fixtures = {
                "health": {"status": "ok", "version": "fixture", "cliReady": True},
                "models": {"models": []},
                "deploy/status": {"overallStatus": "idle", "stages": []},
                "jobs": {"jobs": []},
                "gallery": {"items": []},
                "logs": {"entries": []},
            }
            assert path in fixtures, path
            fulfill(route, fixtures[path])

    def tick(**fields):
        assert events
        events[-1].send(json.dumps({"type": "telemetry.tick", "timestamp": "2026-12-18T00:00:00Z",
                                   "payload": fields}))

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    def record(request):
        path = urlparse(request.url).path
        if request.method == "POST" and path in ("/api/v1/colab/disconnect", "/api/v1/colab/connect"):
            wire_actions.append((path.rsplit("/", 1)[-1], request.post_data_json))

    page.on("request", record)
    page.route("**/*", route_request)
    page.route_web_socket("**/ws/events", lambda socket: events.append(socket))
    page.add_init_script(
        "localStorage.setItem('bettercolab.v1.preferences',"
        "JSON.stringify({backendMode:'live',onboardingCompleted:true}));"
    )
    page.goto("http://localhost:4173/")
    if mobile:
        button("未连显卡").click()
    expect(page.get_by_text("连接异常（需重置）").filter(visible=True)).to_be_visible()
    expect(page.get_by_role("button").filter(has_text="换卡").filter(has_text="T4").filter(has_text="入门轻量")).to_be_visible()

    button("确认绑定").click()
    dialog = page.get_by_role("dialog", name="绑定与管理 Google 邮箱")
    expect(dialog).to_contain_text("重启后请点一次「确认绑定」")
    with page.expect_response(lambda r: r.url.endswith("/colab/status")):
        dialog.get_by_role("button", name="确认绑定", exact=True).click()
    expect(dialog).to_contain_text("绑定成功")
    dialog.get_by_role("button", name="关闭", exact=True).click()
    status.update(cuRemaining=198.65)
    tick(**{**COLAB, "state": "error", "gpuTier": "A100_40G", "cuRemaining": 198.65})
    expect(page.get_by_text("198.7", exact=False).filter(visible=True).first).to_be_visible()

    # Error retry resets the previous connection before sending selected L4.
    page.get_by_role("button").filter(has_text="换卡").filter(has_text="T4").filter(has_text="入门轻量").click()
    page.get_by_role("button", name="L4 24G", exact=False).first.click()
    with page.expect_request(lambda r: r.url.endswith("/colab/connect")):
        button("选择并立即连接显卡").click()
    assert [a[0] for a in wire_actions] == ["disconnect", "connect"], wire_actions
    assert wire_actions[-1][1]["gpuTier"] == "L4"
    assert wire_actions[-1][1]["manualDrive"] is True

    expect(button("取消连接")).to_be_visible()
    hint = "请使用与 BetterColab 相同的 Google 账号，并在权限页勾选 Google Drive 复选框后点「继续」。"
    events[-1].send(json.dumps({"type": "log.entry", "timestamp": "2026-12-18T00:00:00Z",
                                "payload": {"id": "drive", "timestamp": "2026-12-18T00:00:00Z",
                                            "source": "colab", "level": "INFO", "message": hint}}))
    prompt = page.get_by_role("status").filter(has_text=hint).filter(visible=True)
    expect(prompt).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith("/colab/status")):
        button("取消连接").click()
    expect(button("正在取消连接…")).to_be_disabled()
    expect(prompt).to_have_count(0)
    assert [a[0] for a in wire_actions] == ["disconnect", "connect"], wire_actions
    with page.expect_response(lambda r: r.url.endswith("/colab/disconnect")):
        status.update(state="connecting", gpuTier="L4")
        tick(**status)
    expect(button("本地一键连接显卡")).to_be_visible()
    assert len(pending) == 1
    # Deliberately return a stale success, not just a canceled response.
    with page.expect_response(lambda r: r.url.endswith("/colab/connect")):
        fulfill(pending.pop(), {**status, "state": "connected", "gpuTier": "L4", "cuRemaining": 1.1})
    expect(button("本地一键连接显卡")).to_be_visible()
    expect(page.get_by_text("198.7", exact=False).filter(visible=True).first).to_be_visible()
    # A second genuine attempt should wait for explicit browser confirmation.
    with page.expect_request(lambda r: r.url.endswith("/colab/connect")):
        button("本地一键连接显卡").click()
    status.update(state="connecting", drivePromptId="a" * 32)
    tick(state="connecting", gpuTier="L4")
    modal = page.get_by_role("dialog", name="完成 Google Drive 授权")
    expect(modal).to_be_visible()
    assert not confirmations
    with page.expect_response(lambda r: r.url.endswith("/colab/drive-confirm")):
        modal.get_by_role("button", name="我已授权，继续").click()
    expect(modal).to_have_count(0)
    assert confirmations == [{"promptId": "a" * 32}]
    assert len(pending) == 1
    status.update(state="connected")
    fulfill(pending.pop(), status)
    expect(button("断开并释放实例")).to_be_visible()
    assert not errors, errors
    ctx.close()
    print(f"{size['width']}px: saved sign-in, CU WS sync, preferred GPU, error reset, early cancel, late result ignored")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--chromium")
    args = parser.parse_args()
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=args.chromium, headless=True, args=["--disable-dev-shm-usage"])
        try:
            check(browser, False)
            check(browser, True)
        finally:
            browser.close()
