"""Offline interaction test for the built desktop/mobile UI, no Google calls.

Run npm run build, then install Python Playwright and its Chromium browser.
python tests/browser_smoke.py [--chromium /path/to/headless-shell]
All network routes, including WebSocket, are intercepted before navigation.
"""
import argparse
import json
import mimetypes
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
MODELS = json.loads((ROOT.parent.parent / "shared/recipes/catalog.v1.json").read_text())["models"]
COLAB = dict(state="disconnected",gpuTier="T4",vramTotalGb=0,vramUsedGb=0,ramTotalGb=0,
             ramUsedGb=0,driveTotalGb=100,driveUsedGb=10,cuRemaining=35,cuBurnRatePerHour=0,idleRemainingSeconds=0)
MODEL = MODELS[0]
VID = MODEL["variants"][0]["id"]
MID = MODEL["id"]
CFG = dict(driveModelsRoot="MyDrive/BetterColab/models",localOutputDir="sentinel-output",backupToDrive=True,
           preferredGpuTier="T4",defaultModelId=MID,defaultVariantId=VID,idleTimeoutMinutes=30,onboardingCompleted=True)
def vr(model,variant,passed):
    files = [dict(fileId=f["id"],filename=f["filename"],drivePath=f["driveRelativePath"],expectedBytes=f["sizeBytes"],
                  actualBytes=f["sizeBytes"] if passed else 0,status="verified" if passed else "missing",hasPartFile=False)
             for f in variant["files"]]
    return dict(modelId=model["id"],variantId=variant["id"],passed=passed,verifiedCount=len(files) if passed else 0,
                totalCount=len(files),missingBytes=0 if passed else sum(f["expectedBytes"] for f in files),
                checkedAt="2026-01-01T00:00:00Z", files=files)
def check(browser,mobile):
    ctx=browser.new_context(viewport={"width":390 if mobile else 1440,"height":844 if mobile else 900})
    page=ctx.new_page()
    errors=[]
    page.on("pageerror",lambda err:errors.append(str(err)))
    state=dict(auth=False,block=True,pending=False,login_route=None,missing=False)
    calls=[]
    def route(r):
        url=urlparse(r.request.url)
        if url.hostname=="localhost" and url.port==4173:
            f=(ROOT/'dist'/url.path.lstrip('/')).resolve()
            if f.is_dir(): f=f/'index.html'
            assert f.is_relative_to((ROOT/'dist').resolve())
            if f.is_file(): r.fulfill(body=f.read_bytes(),content_type=mimetypes.guess_type(f.name)[0] or 'application/octet-stream')
            else: r.fulfill(status=404,body='')
            return
        assert url.hostname=='127.0.0.1' and url.port==8765,r.request.url
        path=url.path.removeprefix('/api/v1/')
        method=r.request.method
        headers={'Access-Control-Allow-Origin':'http://localhost:4173','Access-Control-Allow-Headers':'content-type',
                 'Access-Control-Allow-Methods':'GET, POST, PATCH, OPTIONS'}
        def reply(value=None,status=200):
            r.fulfill(status=status,headers=headers,content_type='application/json',body=json.dumps(value))
        if method=='OPTIONS': reply();return
        body=r.request.post_data_json if r.request.post_data else None
        calls.append((method,path,body))
        if path=='health': reply(dict(status="ok",version="test",cliReady=True))
        elif path=='auth/status':reply(dict(authenticated=state['auth'],adcAvailable=True,customClientConfigured=False))
        elif path=='auth/login':
            if state['pending']:
                state['login_route']=r
            else:
                state['auth']=True
                reply(dict(authenticated=True,email="test@example.invalid",authMethod="adc"))
        elif path=='auth/cancel':
            state['pending']=False
            reply(dict(authenticated=False))
            old = state.pop('login_route',None)
            if old is not None: old.fulfill(status=409,headers=headers,content_type='application/json',body=json.dumps({'detail':'已取消本次登录。'}))
        elif path=='auth/logout':
            state['auth']=False;reply()
        elif path=='config': reply({**CFG,**(body or {})})
        elif path=='config/maintenance':reply(dict(config=CFG,deletedFiles=0,freedBytes=0))
        elif path=='colab/status':reply(COLAB)
        elif path=='colab/connect':reply({**COLAB,"state":"connected","gpuTier":body['gpuTier']})
        elif path=='deploy/status':reply(dict(overallStatus="idle",stages=[]))
        elif path=='jobs':reply({"jobs":[]})
        elif path=='gallery':reply({"items":[]})
        elif path.startswith('logs'):reply({"entries":[]})
        elif path=='models':
            reply({"models":[{"manifest":m,"verifyByVariant":{v['id']:vr(m,v,m==MODEL) for v in m['variants']}} for m in MODELS]})
        elif path.endswith('/uninstall'):
            if state['block']: reply({"detail":"请先释放正在运行的模型。"},409)
            else:reply(dict(deletedFiles=1,freedBytes=4000,verifyReport=vr(MODEL,MODEL['variants'][0],False),colabStatus=COLAB))
        elif path.endswith('/verify'): reply(vr(MODEL,MODEL['variants'][0],True))
        elif path.endswith(('/download','/resume-missing')):reply()
        elif path.endswith('/switch'):reply(vr(MODEL,MODEL['variants'][0],False),409)
        else:raise AssertionError(path)
    page.route('**/*',route)
    page.route_web_socket('**/ws/events',lambda ws:None)
    # Choose Live against an intercepted loopback service, never touch actual credentials.
    page.add_init_script("""localStorage.setItem('bettercolab.v1.preferences',JSON.stringify({backendMode:'live',privacyBlur:true}))""")
    page.goto('http://localhost:4173/')
    def button(name,exact=True,root=page):return root.get_by_role('button',name=name,exact=exact)
    nav=page.locator('nav:visible').get_by_role('button').filter(has_text="模型仓库")
    nav.click()
    download=page.get_by_role('button',name='云端直下到 Drive',exact=True).first
    download.click()
    dialog=page.get_by_role('dialog')
    expect(dialog).to_contain_text("请先绑定")
    assert not any(path.endswith('/download') or path=='colab/connect' for _,path,_ in calls)
    state['pending']=True
    button('开始绑定',root=dialog).click()
    expect(dialog).to_contain_text("选择账号")
    button('取消本次绑定',root=dialog).click()
    expect(dialog).to_contain_text("已取消")
    state['login_route']=None
    button("开始绑定",root=dialog).click()
    expect(dialog).to_contain_text('绑定成功')
    assert any(path=='auth/login' and data=={'method':'auto'} for _,path,data in calls)
    button('关闭',root=dialog).click()
    # Backups: correct opt-in transfer flag; no credential is forwarded.
    page.get_by_role('button',name='存本地设备 + Drive 双存',exact=False).click()
    with page.expect_request_finished(lambda req: req.method == 'POST' and req.url.endswith('/download')):
        page.get_by_role('button',name='下载并双存本地+云端').first.click()
    assert any(path.endswith('/download') and data.get('backupLocal') for _,path,data in calls)
    # Confirmation cancel never deletes; active conflict remains retryable.
    clean=button('卸载 / 清理文件').first
    clean.click()
    expect(dialog.get_by_role('checkbox')).to_be_checked()
    button('取消',root=dialog).click()
    assert not any(path.endswith('/uninstall') for _,path,_ in calls)
    clean.click();button('仅本地备份',root=dialog).click();button('确认清理残留',root=dialog).click()
    expect(dialog.get_by_role('alert')).to_contain_text('请先释放')
    state['block']=False
    button('确认清理残留',root=dialog).click();expect(dialog).to_have_count(0)
    assert any(path==f'models/{MID}/uninstall' and data=={'variantId':VID,'scope':'local','cleanResidualsOnly':True} for _,path,data in calls)
    # Local deletion returned failed local verification and MUST NOT change the Drive gate.
    assert clean.is_visible()
    # A real manifest-block 409 opens (and keeps) the file verification drawer.
    page.get_by_role('button',name='当前正在使用 · 去创作台').first.click()
    expect(page.get_by_text('已强制阻断进入部署阶段')).to_be_visible()
    if mobile: expect(page.get_by_text('缺文件禁止部署')).to_be_disabled()
    # New session for settings; no user account calls on modal open.
    page.reload()
    button("全局设置" if mobile else "设置").click()
    button('清理应用运行缓存').click();expect(dialog).to_contain_text('不会删除');button('确认清理',root=dialog).click();expect(dialog).to_have_count(0)
    button('重置本地配置').click();button('确认重置',root=dialog).click();expect(dialog).to_have_count(0)
    assert [b for _,p,b in calls if p=='config/maintenance']==[{'action':'clear_cache'},{'action':'reset_config'}]
    expect(page.get_by_label("本地成品自动保存目录")).to_have_value("sentinel-output")
    proxy=page.get_by_label('出站网络代理')
    proxy.fill('http://127.0.0.1:7890');button('保存网络代理').click()
    expect(page.get_by_text('已保存出站代理地址。')).to_be_visible()
    assert any(p=='config' and b=={'networkProxyUrl':'http://127.0.0.1:7890'} for _,p,b in calls)
    proxy.fill('');button('保存网络代理').click();expect(page.get_by_text('已恢复跟随系统代理。')).to_be_visible();assert any(p=='config' and b=={'networkProxyUrl':''} for _,p,b in calls)
    assert not errors,errors
    ctx.close()
    print(('390px mobile' if mobile else '1440px desktop')+': auth gate, cancel + success, backup opt-in, uninstall cancel / 409 / local scope, gate drawer, maintenance + proxy OK')

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--chromium')
    args=parser.parse_args()
    with sync_playwright() as p:
        browser=p.chromium.launch(executable_path=args.chromium,headless=True,args=['--disable-dev-shm-usage'])
        try:
            check(browser,False);check(browser,True)
        finally:browser.close()
