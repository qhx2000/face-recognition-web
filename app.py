#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
人脸识别 · 年龄 / 性别 / 表情（教学演示）
沿用飞桨代码中的百度智能云人脸识别接口与逻辑：
  - AipFace(APP_ID, API_KEY, SECRET_KEY).detect(image, 'BASE64', options)
  - options = {'face_field': 'age,gender,beauty,expression', 'max_face_num': 10}
  - 性别 / 表情中文映射与原代码一致（另补 expression='none' -> 无表情，实测会出现）
装了 baidu-aip 就走官方 SDK；没装则走等价的 REST 调用（OAuth 取 token + detect 接口），
逻辑、字段、映射完全相同。零第三方依赖也能跑（仅标准库）。

密钥来源（优先级从高到低，绝不写进代码）：
  1. 网页「设置」里填的密钥（存在浏览器 localStorage，随请求发给本服务，服务端不落盘）
  2. 环境变量 BAIDU_APP_ID / BAIDU_API_KEY / BAIDU_SECRET_KEY
"""
import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------- 中文映射（与原飞桨代码一致） ----------
GM = {'male': '男', 'female': '女'}
EM = {'smile': '微笑', 'neutral': '无表情', 'laugh': '大笑', 'none': '无表情'}

ENV_KEYS = {
    'app_id': os.environ.get('BAIDU_APP_ID', '').strip(),
    'api_key': os.environ.get('BAIDU_API_KEY', '').strip(),
    'secret_key': os.environ.get('BAIDU_SECRET_KEY', '').strip(),
}

_token_cache = {}  # sha256(api_key) -> (access_token, expires_at)

# 公开部署时保护服务器密钥的免费额度：同一 IP 每分钟 / 每天上限（用自己密钥的访客不受限）
RATE_PER_MIN = int(os.environ.get('RATE_LIMIT_PER_MIN', '10'))
RATE_PER_DAY = int(os.environ.get('RATE_LIMIT_PER_DAY', '100'))
_rate = {}  # ip -> [minute_window, min_count, day_window, day_count]


def rate_limited(ip):
    now = time.time()
    minute, day = int(now // 60), int(now // 86400)
    rec = _rate.get(ip)
    if not rec or rec[2] != day:
        rec = [minute, 0, day, 0]
    if rec[0] != minute:
        rec[0], rec[1] = minute, 0
    rec[1] += 1
    rec[3] += 1
    _rate[ip] = rec
    return rec[1] > RATE_PER_MIN or rec[3] > RATE_PER_DAY


def _http_json(url, data=None, timeout=30):
    body = None
    headers = {'Content-Type': 'application/json'}
    if data is not None:
        body = json.dumps(data).encode('utf-8')
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def get_access_token(api_key, secret_key):
    cache_key = hashlib.sha256(api_key.encode()).hexdigest()
    cached = _token_cache.get(cache_key)
    if cached and cached[1] > time.time() + 300:
        return cached[0]
    qs = urllib.parse.urlencode({
        'grant_type': 'client_credentials',
        'client_id': api_key,
        'client_secret': secret_key,
    })
    result = _http_json('https://aip.baidubce.com/oauth/2.0/token?' + qs, timeout=20)
    if 'access_token' not in result:
        raise RuntimeError('获取 access_token 失败: %s %s' % (
            result.get('error', ''), result.get('error_description', '')))
    _token_cache[cache_key] = (result['access_token'],
                                time.time() + int(result.get('expires_in', 2592000)))
    return result['access_token']


def detect_faces(image_b64, keys):
    """与原代码相同的调用：client.detect(image, 'BASE64', options)"""
    options = {'face_field': 'age,gender,beauty,expression', 'max_face_num': 10}
    try:
        from aip import AipFace  # 官方 SDK（pip install baidu-aip）
        client = AipFace(keys['app_id'], keys['api_key'], keys['secret_key'])
        return client.detect(image_b64, 'BASE64', options)
    except ImportError:
        token = get_access_token(keys['api_key'], keys['secret_key'])
        url = 'https://aip.baidubce.com/rest/2.0/face/v3/detect?access_token=' + token
        payload = {'image': image_b64, 'image_type': 'BASE64'}
        payload.update(options)
        last_err = None
        for _ in range(2):  # 实测偶发超时，重试一次
            try:
                return _http_json(url, payload, timeout=30)
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = e
        raise last_err


def shape_result(result):
    """把百度返回整理成前端直接能用的结构（中文映射同原代码）。"""
    if result.get('error_code') != 0:
        return {'ok': False, 'error_code': result.get('error_code'),
                'error_msg': result.get('error_msg', '接口报错')}
    faces = []
    for i, face in enumerate(result['result']['face_list'], 1):
        loc = face.get('location', {})
        faces.append({
            'index': i,
            'age': face.get('age'),
            'gender': GM.get(face['gender']['type'], face['gender']['type']),
            'beauty': face.get('beauty'),
            'expression': EM.get(face['expression']['type'], face['expression']['type']),
            'location': {k: loc.get(k) for k in ('left', 'top', 'width', 'height', 'rotation')},
        })
    return {'ok': True, 'face_num': len(faces), 'faces': faces}


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>人脸识别 · 年龄 / 性别 / 表情</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: #0b0e1a; color: #e8eaf2; font-family: "PingFang SC","Microsoft YaHei",system-ui,sans-serif; padding: 22px 28px 40px; }
  header { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
  h1 { font-size: 30px; font-weight: 700; }
  h1 .blue { color: #5b7cff; }
  .badge { background: #16224a; color: #7ea0ff; font-size: 13px; padding: 5px 14px; border-radius: 999px; }
  .spacer { flex: 1; }
  .pill, .btn { background: #1a1f33; border: 1px solid #262c47; color: #dfe3f2; border-radius: 10px; padding: 10px 18px; font-size: 15px; }
  .btn { cursor: pointer; }
  .btn:hover { background: #222945; }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; background: #2ee06f; margin-right: 8px; }
  .dot.off { background: #ff5c5c; }
  #drop { margin-top: 22px; border: 2px dashed #2c3352; border-radius: 18px; background: #12172b;
          min-height: 300px; display: flex; flex-direction: column; align-items: center; justify-content: center;
          gap: 14px; cursor: pointer; text-align: center; padding: 30px; transition: border-color .15s, background .15s; }
  #drop.over { border-color: #5b7cff; background: #16203f; }
  #drop .arrow { font-size: 54px; color: #5b7cff; line-height: 1; }
  #drop .big { font-size: 24px; }
  #drop .small { color: #8b91a9; font-size: 15px; }
  .cols { display: grid; grid-template-columns: 1fr 1fr; gap: 22px; margin-top: 22px; align-items: start; }
  @media (max-width: 900px) { .cols { grid-template-columns: 1fr; } }
  .card { background: #12172b; border: 1px solid #1e2440; border-radius: 16px; overflow: hidden; }
  .card h2 { font-size: 17px; font-weight: 600; padding: 16px 20px; border-bottom: 1px solid #1e2440; display: flex; align-items: center; }
  .card h2 .spacer { flex: 1; }
  .icon-btn { background: #1e2440; border: none; color: #aab1cc; width: 34px; height: 34px; border-radius: 8px; cursor: pointer; font-size: 16px; margin-left: 8px; }
  .icon-btn:hover { background: #28305a; color: #fff; }
  #stage { position: relative; margin: 18px; border-radius: 12px; overflow: hidden; display: none; }
  #stage img { width: 100%; display: block; }
  .face-box { position: absolute; border: 2px solid #4d8dff; border-radius: 4px; pointer-events: none; }
  .face-box.female { border-color: #ff5ca8; }
  .face-tag { position: absolute; transform: translateY(-100%); background: #4d8dff; color: #fff;
              font-size: 12px; padding: 2px 7px; border-radius: 5px; white-space: nowrap; }
  .face-tag.female { background: #ff5ca8; }
  #empty { padding: 46px 20px; text-align: center; color: #8b91a9; }
  #results { padding: 16px; display: flex; flex-direction: column; gap: 14px; }
  .face-card { background: #0d1122; border: 1px solid #1e2440; border-left: 3px solid #5b7cff; border-radius: 12px; padding: 14px 18px; }
  .face-card h3 { font-size: 17px; margin-bottom: 10px; }
  .chips { display: flex; flex-wrap: wrap; gap: 8px; }
  .chip { background: #1c2447; color: #b9c6ff; font-size: 14px; padding: 5px 13px; border-radius: 999px; }
  #toast { position: fixed; left: 50%; bottom: 28px; transform: translateX(-50%); background: #2a1530; color: #ffb3c8;
           border: 1px solid #5c2440; padding: 12px 20px; border-radius: 10px; display: none; max-width: 90vw; z-index: 50; }
  .modal-bg { position: fixed; inset: 0; background: rgba(4,6,14,.7); display: none; align-items: center; justify-content: center; z-index: 40; }
  .modal { background: #141a30; border: 1px solid #28305a; border-radius: 16px; padding: 24px; width: min(440px, 92vw); }
  .modal h2 { font-size: 19px; margin-bottom: 6px; }
  .modal p { color: #8b91a9; font-size: 13px; margin-bottom: 16px; line-height: 1.6; }
  .modal label { display: block; font-size: 14px; margin: 12px 0 6px; color: #c6cbdf; }
  .modal input { width: 100%; background: #0d1122; border: 1px solid #28305a; border-radius: 9px; color: #fff; padding: 11px 13px; font-size: 14px; }
  .modal .row { display: flex; gap: 10px; margin-top: 20px; }
  .modal .row .btn { flex: 1; }
  .btn.primary { background: #3d5bff; border-color: #3d5bff; color: #fff; }
  .spin { display: inline-block; width: 18px; height: 18px; border: 3px solid #2c3352; border-top-color: #5b7cff;
          border-radius: 50%; animation: sp 0.8s linear infinite; vertical-align: -3px; margin-right: 8px; }
  @keyframes sp { to { transform: rotate(360deg); } }
</style>
</head>
<body>
<header>
  <h1><span class="blue">人脸识别</span> · 年龄 / 性别 / 表情</h1>
  <span class="badge">教学演示</span>
  <div class="spacer"></div>
  <span class="pill"><span class="dot off" id="statusDot"></span><span id="statusText">检测接口…</span></span>
  <button class="btn" id="settingsBtn">⚙ 设置</button>
  <button class="btn" id="clearBtn">清空</button>
</header>

<div id="drop">
  <div class="arrow">⬆</div>
  <div class="big">把照片拖进来，自动识别年龄·性别·表情</div>
  <div class="small">也可以点击选择图片 · 支持 JPG / PNG 格式</div>
  <input type="file" id="file" accept="image/jpeg,image/png" hidden>
</div>

<div class="cols">
  <section class="card">
    <h2>上传图片<span class="spacer"></span>
      <button class="icon-btn" id="againBtn" title="重新识别">↻</button>
      <button class="icon-btn" id="removeBtn" title="移除图片">✕</button>
    </h2>
    <div id="stage"><img id="preview" alt="上传的图片"></div>
    <div id="empty">还没有上传图片</div>
  </section>
  <section class="card">
    <h2>识别结果</h2>
    <div id="results"><div id="empty2" style="color:#8b91a9;text-align:center;padding:30px 10px;">上传照片后，这里显示每张人脸的年龄、性别、颜值和表情</div></div>
  </section>
</div>

<div class="modal-bg" id="modalBg">
  <div class="modal">
    <h2>接口设置</h2>
    <p>填入百度智能云人脸识别应用的密钥。只保存在你自己的浏览器里，识别时发给本服务调用接口，服务端不保存。留空则使用服务器环境变量里配置的密钥。</p>
    <label>APP_ID</label><input id="inAppId" autocomplete="off" placeholder="百度智能云应用的 AppID">
    <label>API_KEY</label><input id="inApiKey" autocomplete="off">
    <label>SECRET_KEY</label><input id="inSecretKey" type="password" autocomplete="off">
    <div class="row">
      <button class="btn" id="cancelSettings">取消</button>
      <button class="btn primary" id="saveSettings">保存并测试连接</button>
    </div>
  </div>
</div>
<div id="toast"></div>

<script>
const $ = id => document.getElementById(id);
const drop = $('drop'), fileInput = $('file'), stage = $('stage'), preview = $('preview');
let lastImageB64 = null, lastSentSize = null, serverConfigured = false;

function toast(msg) {
  const t = $('toast'); t.textContent = msg; t.style.display = 'block';
  clearTimeout(t._h); t._h = setTimeout(() => t.style.display = 'none', 4500);
}
function savedKeys() {
  try { return JSON.parse(localStorage.getItem('baiduFaceKeys') || 'null'); } catch { return null; }
}
function setStatus(ok, text) {
  $('statusDot').className = 'dot' + (ok ? '' : ' off');
  $('statusText').textContent = text;
}
async function refreshStatus() {
  if (savedKeys()?.api_key) { setStatus(true, '接口已连接'); return; }
  try {
    const r = await (await fetch('/api/status')).json();
    serverConfigured = !!r.configured;
    setStatus(serverConfigured, serverConfigured ? '接口已连接' : '未配置接口');
  } catch { setStatus(false, '服务未连接'); }
}

drop.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', () => fileInput.files[0] && handleFile(fileInput.files[0]));
['dragenter','dragover'].forEach(e => drop.addEventListener(e, ev => { ev.preventDefault(); drop.classList.add('over'); }));
['dragleave','drop'].forEach(e => drop.addEventListener(e, ev => { ev.preventDefault(); drop.classList.remove('over'); }));
drop.addEventListener('drop', ev => { const f = ev.dataTransfer.files[0]; if (f) handleFile(f); });

async function handleFile(file) {
  if (!/image\/(jpeg|png)/.test(file.type)) { toast('只支持 JPG / PNG 图片'); return; }
  const url = URL.createObjectURL(file);
  const img = new Image();
  img.onload = async () => {
    preview.src = url;
    stage.style.display = 'block'; $('empty').style.display = 'none';
    stage.querySelectorAll('.face-box,.face-tag').forEach(el => el.remove());
    // 过大的图先缩到最长边 1920 再发，避免超过百度接口大小限制
    const scale = Math.min(1, 1920 / Math.max(img.naturalWidth, img.naturalHeight));
    const c = document.createElement('canvas');
    c.width = Math.round(img.naturalWidth * scale); c.height = Math.round(img.naturalHeight * scale);
    c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
    lastSentSize = { w: c.width, h: c.height };
    lastImageB64 = c.toDataURL('image/jpeg', 0.88).split(',')[1];
    await recognize();
  };
  img.src = url;
}

async function recognize() {
  if (!lastImageB64) { toast('先上传一张照片'); return; }
  $('results').innerHTML = '<div style="text-align:center;padding:30px 10px;color:#aab1cc;"><span class="spin"></span>识别中…</div>';
  try {
    const resp = await fetch('/api/detect', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ image: lastImageB64, keys: savedKeys() || undefined })
    });
    const data = await resp.json();
    if (!data.ok) {
      $('results').innerHTML = '<div style="text-align:center;padding:30px 10px;color:#ff9db8;">识别失败</div>';
      toast(friendlyError(data));
      if (data.error_code === 'NO_KEYS') openSettings();
      return;
    }
    renderResults(data.faces);
  } catch (e) {
    $('results').innerHTML = '<div style="text-align:center;padding:30px 10px;color:#ff9db8;">识别失败</div>';
    toast('网络错误：' + e.message);
  }
}

function friendlyError(d) {
  const map = {
    17: '今日免费调用次数已用完', 18: '调用太频繁（QPS 超限），稍等再试',
    19: '总调用量已达上限', 110: 'access_token 无效，检查密钥', 111: 'access_token 过期，请重试',
    222202: '图片里没有检测到人脸', 222203: '图片里人脸太小或太模糊',
    222204: '图片解析失败，换一张试试', 216201: '图片格式不支持，只支持 JPG/PNG',
    216202: '图片太大，请压缩后重试'
  };
  if (d.error_code === 'NO_KEYS') return '还没配置百度接口密钥，先在「设置」里填';
  return (map[d.error_code] || d.error_msg || '接口报错') + (d.error_code ? `（${d.error_code}）` : '');
}

function renderResults(faces) {
  stage.querySelectorAll('.face-box,.face-tag').forEach(el => el.remove());
  if (!faces.length) {
    $('results').innerHTML = '<div style="text-align:center;padding:30px 10px;color:#8b91a9;">没有检测到人脸</div>';
    return;
  }
  for (const f of faces) {
    const loc = f.location, female = f.gender === '女';
    const box = document.createElement('div');
    box.className = 'face-box' + (female ? ' female' : '');
    box.style.left = (loc.left / lastSentSize.w * 100) + '%';
    box.style.top = (loc.top / lastSentSize.h * 100) + '%';
    box.style.width = (loc.width / lastSentSize.w * 100) + '%';
    box.style.height = (loc.height / lastSentSize.h * 100) + '%';
    const tag = document.createElement('div');
    tag.className = 'face-tag' + (female ? ' female' : '');
    tag.textContent = `第${f.index}张 ${f.gender}`;
    tag.style.left = box.style.left; tag.style.top = box.style.top;
    stage.append(box, tag);
  }
  $('results').innerHTML = faces.map(f => `
    <div class="face-card">
      <h3>第 ${f.index} 张人脸</h3>
      <div class="chips">
        <span class="chip">年龄：${f.age}岁</span>
        <span class="chip">性别：${f.gender}</span>
        <span class="chip">颜值：${Number(f.beauty).toFixed(2)}</span>
        <span class="chip">表情：${f.expression}</span>
      </div>
    </div>`).join('');
}

function clearAll() {
  lastImageB64 = null; fileInput.value = '';
  stage.style.display = 'none'; $('empty').style.display = 'block';
  $('results').innerHTML = '<div style="color:#8b91a9;text-align:center;padding:30px 10px;">上传照片后，这里显示每张人脸的年龄、性别、颜值和表情</div>';
}
$('clearBtn').onclick = clearAll;
$('removeBtn').onclick = clearAll;
$('againBtn').onclick = recognize;

// 设置弹窗
function openSettings() {
  const k = savedKeys() || {};
  $('inAppId').value = k.app_id || ''; $('inApiKey').value = k.api_key || ''; $('inSecretKey').value = k.secret_key || '';
  $('modalBg').style.display = 'flex';
}
$('settingsBtn').onclick = openSettings;
$('cancelSettings').onclick = () => $('modalBg').style.display = 'none';
$('modalBg').addEventListener('click', e => { if (e.target === $('modalBg')) $('modalBg').style.display = 'none'; });
$('saveSettings').onclick = async () => {
  const keys = { app_id: $('inAppId').value.trim(), api_key: $('inApiKey').value.trim(), secret_key: $('inSecretKey').value.trim() };
  if (!keys.api_key || !keys.secret_key) { toast('API_KEY 和 SECRET_KEY 都要填'); return; }
  $('saveSettings').textContent = '测试中…';
  try {
    const r = await (await fetch('/api/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ keys })
    })).json();
    if (r.ok) {
      localStorage.setItem('baiduFaceKeys', JSON.stringify(keys));
      $('modalBg').style.display = 'none';
      setStatus(true, '接口已连接'); toast('连接成功，密钥已保存到本浏览器');
      if (lastImageB64) recognize();
    } else toast('连接失败：' + (r.error_msg || '检查密钥是否填对'));
  } catch (e) { toast('测试失败：' + e.message); }
  $('saveSettings').textContent = '保存并测试连接';
};

refreshStatus();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length > 8 * 1024 * 1024:
            raise ValueError('请求太大')
        return json.loads(self.rfile.read(length).decode('utf-8') or '{}')

    @staticmethod
    def _pick_keys(body):
        k = (body or {}).get('keys') or {}
        keys = {
            'app_id': (k.get('app_id') or ENV_KEYS['app_id'] or '').strip(),
            'api_key': (k.get('api_key') or ENV_KEYS['api_key'] or '').strip(),
            'secret_key': (k.get('secret_key') or ENV_KEYS['secret_key'] or '').strip(),
        }
        return keys if keys['api_key'] and keys['secret_key'] else None

    def do_GET(self):
        if self.path in ('/', '/index.html'):
            self._send(200, PAGE.encode('utf-8'), 'text/html; charset=utf-8')
        elif self.path == '/api/status':
            self._send(200, {'configured': bool(ENV_KEYS['api_key'] and ENV_KEYS['secret_key'])})
        elif self.path == '/health':
            self._send(200, {'ok': True})
        else:
            self._send(404, {'ok': False, 'error_msg': 'not found'})

    def do_POST(self):
        try:
            body = self._read_json()
        except Exception as e:
            return self._send(400, {'ok': False, 'error_msg': '请求格式错误: %s' % e})
        keys = self._pick_keys(body)
        if self.path == '/api/test':
            if not keys:
                return self._send(200, {'ok': False, 'error_code': 'NO_KEYS', 'error_msg': '未填写密钥'})
            try:
                get_access_token(keys['api_key'], keys['secret_key'])
                return self._send(200, {'ok': True})
            except Exception as e:
                return self._send(200, {'ok': False, 'error_msg': str(e)})
        if self.path == '/api/detect':
            if not keys:
                return self._send(200, {'ok': False, 'error_code': 'NO_KEYS', 'error_msg': '未配置接口密钥'})
            using_server_keys = not ((body.get('keys') or {}).get('api_key'))
            if using_server_keys:
                ip = (self.headers.get('X-Forwarded-For') or self.client_address[0]).split(',')[0].strip()
                if rate_limited(ip):
                    return self._send(200, {'ok': False, 'error_code': 'RATE_LIMIT',
                                            'error_msg': '识别次数太频繁，请稍后再试，或在「设置」里填自己的百度密钥'})
            image = (body.get('image') or '').split(',')[-1].strip()
            if not image:
                return self._send(200, {'ok': False, 'error_msg': '没有收到图片'})
            try:
                base64.b64decode(image, validate=True)
            except Exception:
                return self._send(200, {'ok': False, 'error_msg': '图片数据损坏'})
            try:
                result = detect_faces(image, keys)
                return self._send(200, shape_result(result))
            except Exception as e:
                return self._send(200, {'ok': False, 'error_msg': '调用百度接口失败: %s' % e})
        return self._send(404, {'ok': False, 'error_msg': 'not found'})

    def log_message(self, fmt, *args):  # 不记录请求细节，避免密钥相关信息进日志
        pass


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '8000'))
    print('人脸识别网页已启动: http://0.0.0.0:%d' % port)
    print('接口密钥:', '已通过环境变量配置' if ENV_KEYS['api_key'] else '未配置（可在网页「设置」里填）')
    ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()
