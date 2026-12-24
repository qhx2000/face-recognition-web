#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站视频弹幕情感分析（公开网页版）
按老师参考文档《B站视频弹幕情感分析（飞桨代码）.docx》①～⑧ 的流程改写：
  ① 环境准备 / ② 清洗抽样 / ③ 取 cid + 拉弹幕 / ④ 单条情感分析
  ⑤ 输入视频 -> 拉弹幕 -> 清洗 -> 抽样 / ⑥ 逐条分析 / ⑦ 统计结论 / ⑧ 图表 + 导出
与作业脚本 bilibili_danmaku_sentiment.py 的逻辑、词典、统计公式完全一致，
只是改成网页：粘贴 B 站链接或 BV 号 -> 后台任务逐条分析 -> 轮询看进度和结果。

密钥原则（重要）：
  - 代码和公开仓库里绝不写任何真实密钥。老师参考文档里的那套密钥只用于课堂作业，
    不能放到公开网站上，否则任何人都能刷爆它的免费额度。
  - 密钥来源（优先级从高到低，服务端不落盘）：
    1. 网页「设置」里填的百度智能云密钥（存在浏览器 localStorage，随请求发给本服务）
    2. 环境变量 BAIDU_APP_ID / BAIDU_API_KEY / BAIDU_SECRET_KEY（部署者自己填）
  - 没有密钥时自动用本地情感词典法兜底（作业任务 3-3 同款），不用等也能出结果，
    只是准确率不如百度接口，结果里会逐条标注 source=baidu / lexicon。

零第三方依赖，仅标准库。部署：用本目录 Dockerfile，端口读 PORT（默认 8000）。
"""
import csv
import html as html_lib
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------- 常量（与作业脚本一致） ----------
LABELS = {0: '消极', 1: '中性', 2: '积极'}
BAR_COLORS = {'积极': '#4CAF50', '中性': '#FFC107', '消极': '#F44336'}
SAMPLE_N_DEFAULT = 100
SLEEP_SEC = 1.0  # 百度免费额度 2 QPS，每条间隔 1 秒

HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'),
    'Referer': 'https://www.bilibili.com/',
    'Accept-Encoding': 'identity',
}

def _read_resp(resp):
    """urllib 不像 requests 那样自动解压：按 Content-Encoding 手动解 gzip/deflate。"""
    raw = resp.read()
    enc = (resp.headers.get('Content-Encoding') or '').lower()
    if enc == 'gzip':
        import gzip
        return gzip.decompress(raw)
    if enc == 'deflate':
        import zlib
        try:
            return zlib.decompress(raw)
        except Exception:
            return zlib.decompress(raw, -15)
    return raw

def _env_key(name):
    value = os.environ.get(name, '').strip()
    return '' if value.upper() == 'REPLACE_ME' else value

ENV_KEYS = {
    'app_id': _env_key('BAIDU_APP_ID'),
    'api_key': _env_key('BAIDU_API_KEY'),
    'secret_key': _env_key('BAIDU_SECRET_KEY'),
}
ENV_KEYS_CONFIGURED = bool(ENV_KEYS['api_key'] and ENV_KEYS['secret_key'])

# 公开部署保护：同一 IP 每分钟 / 每天最多发起分析次数（用自己密钥的访客同样受 B 站限流保护）
RATE_PER_MIN = int(os.environ.get('RATE_LIMIT_PER_MIN', '10'))
RATE_PER_DAY = int(os.environ.get('RATE_LIMIT_PER_DAY', '100'))
_rate = {}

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

# ---------- ② 文本清洗与等间隔抽样 ----------
def parse_bvid(s):
    s = (s or '').strip()
    m = re.search(r'BV[0-9A-Za-z]{10}', s)
    return m.group(0) if m else ''

def _bvid_from_err(e):
    """HTTPError 里也可能藏着 BV：412 风控页的最终 URL（geturl）就是视频页地址，
    302 的 Location 头也是。之前 except 直接丢掉，才导致短链在云服务器上解析失败。"""
    try:
        bvid = parse_bvid(e.geturl() or '')
        if bvid:
            return bvid
    except Exception:
        pass
    try:
        bvid = parse_bvid((e.headers or {}).get('Location') or '')
        if bvid:
            return bvid
    except Exception:
        pass
    try:
        body = e.read().decode('utf-8', errors='ignore') if hasattr(e, 'read') else ''
        return parse_bvid(body)
    except Exception:
        return ''

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 不跟随跳转，只拿 302 的 Location 头

def resolve_bvid(s):
    """先直接抠 BV；是 b23.tv 短链就解析跳转。云服务器 IP 常被 B 站视频页拦成 412，
    但 302 跳转目标本身就含 BV，所以三路都从 Location / 最终 URL 里抠，不只看正文。"""
    bvid = parse_bvid(s)
    if bvid:
        return bvid
    if 'b23.tv' not in (s or ''):
        return ''
    url = s.strip()
    # 第1路：不跟随跳转，直接读 302 的 Location 头（最稳，根本不碰视频页）
    try:
        opener = urllib.request.build_opener(_NoRedirect)
        req = urllib.request.Request(url, headers=HEADERS, method='HEAD')
        try:
            with opener.open(req, timeout=10) as resp:
                bvid = parse_bvid(resp.geturl())
                if bvid:
                    return bvid
        except urllib.error.HTTPError as e:
            bvid = _bvid_from_err(e)
            if bvid:
                return bvid
    except Exception:
        pass
    # 第2路：跟随跳转拿最终 URL（视频页 412 也不怕，geturl 里就有 BV）
    for method in ('HEAD', 'GET'):
        try:
            req = urllib.request.Request(url, headers=HEADERS, method=method)
            with urllib.request.urlopen(req, timeout=10) as resp:
                bvid = parse_bvid(resp.geturl())
                if bvid:
                    return bvid
        except urllib.error.HTTPError as e:
            bvid = _bvid_from_err(e)
            if bvid:
                return bvid
        except Exception:
            continue
    return ''

def is_meaningful(t):
    if len(t) < 2 or len(t) > 60:
        return False
    if re.fullmatch(r'[\d:.\s]+', t):
        return False
    core = re.sub(r'[\s\W_]+', '', t)
    if not re.search(r'[\u4e00-\u9fa5A-Za-z]', core):
        return False
    return True

def sample_even(lst, n):
    if len(lst) <= n:
        return list(lst)
    step = len(lst) / float(n)
    return [lst[int(i * step)] for i in range(n)]

def fmt_time(sec):
    sec = int(float(sec))
    return '%02d:%02d' % (sec // 60, sec % 60)

# ---------- ③ 取视频信息（拿 cid）+ 拉弹幕 ----------
_BAD_TITLE_WORDS = ['出错', '错误', '404', '页面不存在', '访问异常',
                    '安全验证', '请求被拦截', '系统繁忙']

def _http_get(url, timeout=12):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, _read_resp(resp).decode('utf-8', errors='ignore')

def _clean_title(t):
    if not t:
        return ''
    t = re.sub(r'[_\-|]\s*哔哩哔哩.*$', '', t)
    t = re.sub(r'[_\-|]\s*bilibili\.com.*$', '', t, flags=re.I)
    t = t.strip()
    if any(w in t for w in _BAD_TITLE_WORDS):
        return ''
    return t

def get_video_info(bvid):
    """返回 (标题, [各分P的cid])；pagelist 最稳先试，view 其次，网页源码兜底。"""
    title, cids = '', []
    # 第1层：pagelist 接口（风控最松，实测稳定可用）
    try:
        status, body = _http_get(
            'https://api.bilibili.com/x/player/pagelist?bvid=' + bvid)
        if status == 200:
            j = json.loads(body)
            if j.get('code') == 0 and j.get('data'):
                cids = [p['cid'] for p in j['data']]
                p0 = j['data'][0].get('part', '')
                if p0 and not re.fullmatch(r'[\w\-]+\.mp4', p0, flags=re.I):
                    title = p0
    except Exception:
        pass
    # 第2层：官方 view 接口
    if not cids or not title:
        try:
            status, body = _http_get(
                'https://api.bilibili.com/x/web-interface/view?bvid=' + bvid)
            if status == 200:
                j = json.loads(body)
                if j.get('code') == 0:
                    if not title:
                        title = j['data'].get('title', '')
                    if not cids:
                        cids = [p['cid'] for p in j['data'].get('pages', [])]
        except Exception:
            pass
    # 第3层：抓网页源码里的 cid 和 <title>（云端 IP 拿到风控页时会判空）
    if not cids or not title:
        try:
            status, body = _http_get('https://www.bilibili.com/video/%s' % bvid)
            if status == 200:
                if not cids:
                    found = re.findall(r'"cid":(\d+)', body)
                    cids = [int(x) for x in dict.fromkeys(found)][:20]
                if not title:
                    m = re.search(r'<title[^>]*>(.*?)</title>', body, re.S | re.I)
                    if m:
                        title = _clean_title(html_lib.unescape(m.group(1)).strip())
        except Exception:
            pass
    if not cids:
        raise RuntimeError('拿不到 cid：BV 号可能不对，或 B 站暂时拦截了服务器 IP，请稍后再试')
    return title, cids

def fetch_danmaku(cid):
    req = urllib.request.Request(
        'https://comment.bilibili.com/%s.xml' % cid, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        content = _read_resp(resp)
    root = ET.fromstring(content)
    out = []
    for d in root.iter('d'):
        p = (d.get('p') or '').split(',')
        try:
            t = float(p[0])
        except Exception:
            t = 0.0
        out.append((t, (d.text or '').strip()))
    return out

# ---------- ④ 单条弹幕情感分析 ----------
_POS_WORDS = {'喜欢': 2, '好看': 2, '漂亮': 2, '美': 2, '棒': 2, '好': 1, '赞': 2,
              '爱': 2, '震撼': 2, '治愈': 2, '感动': 2, '想去': 2, '向往': 2,
              '惊艳': 2, '舒服': 1, '开心': 2, '期待': 1, '推荐': 2, '绝': 2,
              '牛': 2, '强': 1, '快': 1, '火': 1, '优秀': 2, '完美': 2}
_NEG_WORDS = {'贵': 1, '差': 2, '失望': 2, '难': 1, '累': 1, '危险': 2,
              '坑': 2, '高反': 2, '晕': 1, '冷': 1, '远': 1, '堵': 1,
              '垃圾': 2, '无聊': 2, '不好': 2, '太贵': 2}
_NEGATORS = ['不', '没', '不是', '没有', '不太']

def _lexicon_score(text):
    score = 0
    for word, w in sorted(_POS_WORDS.items(), key=lambda x: -len(x[0])):
        if word in text:
            idx = text.find(word)
            prefix = text[max(0, idx - 2):idx]
            score += -w if any(n in prefix for n in _NEGATORS) else w
    for word, w in sorted(_NEG_WORDS.items(), key=lambda x: -len(x[0])):
        if word in text and w > 0:
            idx = text.find(word)
            prefix = text[max(0, idx - 2):idx]
            score += w if any(n in prefix for n in _NEGATORS) else -w
    return score

def analyze_one_lexicon(text):
    s = _lexicon_score(text)
    sentiment = 2 if s >= 2 else (0 if s <= -2 else 1)
    pp = max(0.0, min(1.0, 0.5 + s * 0.12))
    return {'text': text, 'sentiment': sentiment, 'label': LABELS[sentiment],
            'confidence': 0.60, 'positive_prob': pp, 'negative_prob': 1 - pp,
            'score': 2 * pp - 1, 'source': 'lexicon'}

_token_cache = {}

def _baidu_token(api_key, secret_key):
    cached = _token_cache.get(api_key)
    if cached and cached[1] > time.time() + 300:
        return cached[0]
    qs = urllib.parse.urlencode({'grant_type': 'client_credentials',
                                 'client_id': api_key, 'client_secret': secret_key})
    req = urllib.request.Request('https://aip.baidubce.com/oauth/2.0/token?' + qs)
    with urllib.request.urlopen(req, timeout=20) as resp:
        result = json.loads(resp.read().decode('utf-8'))
    if 'access_token' not in result:
        raise RuntimeError('百度 token 失败：%s' % result.get('error_description', result.get('error', '')))
    _token_cache[api_key] = (result['access_token'],
                             time.time() + int(result.get('expires_in', 2592000)))
    return result['access_token']

def analyze_one_baidu(text, keys, token):
    """与 baidu-aip AipNlp.sentimentClassify 等价的 REST 调用。"""
    url = ('https://aip.baidubce.com/rpc/2.0/nlp/v1/sentiment_classify'
           '?access_token=' + urllib.parse.quote(token))
    body = json.dumps({'text': text}).encode('utf-8')
    req = urllib.request.Request(url, data=body,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp_json = json.loads(resp.read().decode('utf-8'))
    code = resp_json.get('error_code', 0)
    if code == 0 and resp_json.get('items'):
        it = resp_json['items'][0]
        return {'text': text, 'sentiment': it['sentiment'],
                'label': LABELS[it['sentiment']], 'confidence': it['confidence'],
                'positive_prob': it['positive_prob'],
                'negative_prob': it['negative_prob'],
                'score': it['positive_prob'] - it['negative_prob'],
                'source': 'baidu'}
    return {'error_code': code, 'error_msg': resp_json.get('error_msg', '百度接口报错')}

def wilson(k, n, z=1.96):
    if n == 0:
        return 0.0, 0.0
    p = k / float(n)
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return (c - h) / d, (c + h) / d

# ---------- 后台任务 ----------
JOBS = {}
JOBS_LOCK = threading.Lock()

def _log(job, msg):
    job['log'].append(msg)
    job['log'] = job['log'][-80:]

def run_job(job_id, bvid, sample_n, keys):
    job = JOBS[job_id]
    try:
        job['status'] = 'running'
        _log(job, '正在取视频信息：%s' % bvid)
        title, cids = get_video_info(bvid)
        job['title'] = title or bvid
        job['progress'] = 5
        _log(job, '视频：%s，分P %d 个' % (job['title'], len(cids)))
        raw_dm = []
        use_cids = [cids[0]]
        for cid in use_cids:
            raw_dm.extend(fetch_danmaku(cid))
        if len(raw_dm) < 20 and len(cids) > 1:
            _log(job, '第一个分P弹幕过少，自动合并全部分P')
            raw_dm = []
            for cid in cids:
                raw_dm.extend(fetch_danmaku(cid))
        job['progress'] = 12
        _log(job, '拉到原始弹幕 %d 条' % len(raw_dm))
        seen, uniq = set(), []
        for t, text in raw_dm:
            if text not in seen:
                seen.add(text)
                uniq.append((t, text))
        clean = [(t, x) for t, x in uniq if is_meaningful(x)]
        sampled = sample_even(clean, sample_n)
        danmaku = [x for _, x in sampled]
        job['total_raw'] = len(raw_dm)
        job['total_valid'] = len(danmaku)
        if not danmaku:
            raise RuntimeError('这个视频没有可分析的有效弹幕（可能弹幕太少或全是无语义内容）')
        _log(job, '原始 %d 条 → 去重 %d 条 → 有效 %d 条 → 抽样 %d 条'
             % (len(raw_dm), len(uniq), len(clean), len(danmaku)))
        # 百度 token：有密钥才取，没有就全程词典法
        token = None
        use_baidu = bool(keys and keys.get('api_key') and keys.get('secret_key'))
        if use_baidu:
            try:
                token = _baidu_token(keys['api_key'], keys['secret_key'])
                _log(job, '已用百度智能云情感接口逐条分析（每条间隔 1 秒）')
            except Exception as e:
                use_baidu = False
                _log(job, '百度 token 失败，改用本地词典法：%s' % e)
        if not use_baidu:
            _log(job, '未填百度密钥，用本地词典法分析（即时出结果，准确率低于百度接口）')
        rows = []
        baidu_fail_streak = 0
        for i, text in enumerate(danmaku, 1):
            r = None
            if use_baidu:
                try:
                    r = analyze_one_baidu(text, keys, token)
                    if 'error_code' in r:
                        if r['error_code'] == 18:
                            time.sleep(2)
                            r = analyze_one_baidu(text, keys, token)
                        if 'error_code' in r:
                            r = None
                except Exception:
                    r = None
                if r is None:
                    # 熔断：百度连续 3 次失败（例如新应用未开通、QPS 为 0，总报 18），
                    # 就别再每条都重试百度了，剩余全部改用词典法，否则 100 条要等 20 分钟。
                    baidu_fail_streak += 1
                    if baidu_fail_streak >= 3:
                        use_baidu = False
                        _log(job, '百度接口连续限流（error 18），剩余弹幕改用本地词典法')
                    r = analyze_one_lexicon(text)
                else:
                    baidu_fail_streak = 0
                time.sleep(SLEEP_SEC)
            else:
                r = analyze_one_lexicon(text)
            rows.append(r)
            job['progress'] = 12 + int(78 * i / len(danmaku))
            job['done'] = i
            if i % 10 == 0 or i == len(danmaku):
                _log(job, '已分析 %d/%d 条' % (i, len(danmaku)))
        # ---------- ⑦⑧ 统计 + 结论 ----------
        total = len(rows)
        pos = sum(1 for r in rows if r['sentiment'] == 2)
        neu = sum(1 for r in rows if r['sentiment'] == 1)
        neg = sum(1 for r in rows if r['sentiment'] == 0)
        scores = [r['score'] for r in rows]
        avg = sum(scores) / total
        p_pos, p_neu, p_neg = pos / total, neu / total, neg / total
        lo_p, hi_p = wilson(pos, total)
        lo_n, hi_n = wilson(neg, total)
        net = (p_pos - p_neg) * 100
        best = max(rows, key=lambda r: r['score'])
        worst = min(rows, key=lambda r: r['score'])
        if lo_p > hi_n:
            verdict = '整体好评（好评率区间完全高于差评率）'
        elif lo_n > hi_p:
            verdict = '整体差评（差评率区间完全高于好评率）'
        elif avg > 0.15:
            verdict = '偏好评，但两率区间重叠'
        elif avg < -0.15:
            verdict = '偏差评，但两率区间重叠'
        else:
            verdict = '褒贬两极分化，未形成明显倾向'
        bins = [0] * 20
        for s in scores:
            idx = min(19, max(0, int((s + 1) / 0.1)))
            bins[idx] += 1
        job['result'] = {
            'bvid': bvid, 'title': job['title'], 'total': total,
            'total_raw': len(raw_dm), 'pos': pos, 'neu': neu, 'neg': neg,
            'p_pos': p_pos, 'p_neu': p_neu, 'p_neg': p_neg,
            'lo_p': lo_p, 'hi_p': hi_p, 'lo_n': lo_n, 'hi_n': hi_n,
            'net': net, 'avg': avg, 'verdict': verdict,
            'best': best, 'worst': worst,
            'n_baidu': sum(1 for r in rows if r.get('source') == 'baidu'),
            'n_lexicon': sum(1 for r in rows if r.get('source') == 'lexicon'),
            'hist_bins': bins, 'rows': rows,
        }
        job['progress'] = 100
        job['status'] = 'done'
        _log(job, '完成：积极 %d 条 %.1f%%，消极 %d 条 %.1f%%，结论：%s'
             % (pos, p_pos * 100, neg, p_neg * 100, verdict))
    except Exception as e:
        job['status'] = 'error'
        job['error'] = str(e)
        _log(job, '失败：%s' % e)


# ---------- HTTP 服务 ----------
def _public_job(job):
    out = {k: v for k, v in job.items() if k != 'result'}
    if job.get('result'):
        r = job['result']
        out['result'] = {k: v for k, v in r.items() if k != 'rows'}
        out['result']['sample_rows'] = r['rows'][:12]
    return out

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_text(self, text, ctype='text/html; charset=utf-8', code=200):
        data = text.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == '/':
            self._send_text(PAGE)
            return
        if parsed.path == '/api/status':
            self._send_json({'baidu_configured': ENV_KEYS_CONFIGURED,
                             'rate_per_min': RATE_PER_MIN,
                             'rate_per_day': RATE_PER_DAY})
            return
        if parsed.path == '/api/job':
            q = urllib.parse.parse_qs(parsed.query)
            job = JOBS.get((q.get('id') or [''])[0])
            if not job:
                self._send_json({'ok': False, 'error': '任务不存在或已过期'}, 404)
                return
            self._send_json({'ok': True, 'job': _public_job(job)})
            return
        if parsed.path == '/api/csv':
            q = urllib.parse.parse_qs(parsed.query)
            job = JOBS.get((q.get('id') or [''])[0])
            if not job or not job.get('result'):
                self._send_text('任务不存在或未完成', 'text/plain; charset=utf-8', 404)
                return
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(['text', 'sentiment', 'label', 'confidence',
                        'positive_prob', 'negative_prob', 'score', 'source'])
            for r in job['result']['rows']:
                w.writerow([r['text'], r['sentiment'], r['label'], r['confidence'],
                            r['positive_prob'], r['negative_prob'], r['score'], r['source']])
            data = ('\ufeff' + buf.getvalue()).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/csv; charset=utf-8')
            self.send_header('Content-Disposition',
                             'attachment; filename="danmaku_%s.csv"' % job['result']['bvid'])
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self._send_text('404', 'text/plain; charset=utf-8', 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != '/api/analyze':
            self._send_json({'ok': False, 'error': '404'}, 404)
            return
        ip = self.client_address[0]
        if rate_limited(ip):
            self._send_json({'ok': False, 'error': '请求太频繁：同一 IP 每分钟最多 %d 次、每天最多 %d 次，请稍后再试'
                             % (RATE_PER_MIN, RATE_PER_DAY)}, 429)
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
            payload = json.loads(self.rfile.read(length).decode('utf-8') or '{}')
        except Exception:
            self._send_json({'ok': False, 'error': '请求体不是合法 JSON'}, 400)
            return
        bvid = resolve_bvid(payload.get('url') or payload.get('bvid') or '')
        if not bvid:
            self._send_json({'ok': False, 'error': '没识别到 BV 号：请粘贴 B 站视频链接或 BV 号，例如 https://www.bilibili.com/video/BV1xVyazfEig'}, 400)
            return
        try:
            sample_n = int(payload.get('sample_n') or SAMPLE_N_DEFAULT)
        except Exception:
            sample_n = SAMPLE_N_DEFAULT
        sample_n = max(10, min(100, sample_n))
        keys_in = payload.get('keys') or {}
        keys = None
        if keys_in.get('api_key') and keys_in.get('secret_key'):
            keys = {'app_id': (keys_in.get('app_id') or '').strip(),
                    'api_key': keys_in['api_key'].strip(),
                    'secret_key': keys_in['secret_key'].strip()}
        elif ENV_KEYS_CONFIGURED:
            keys = dict(ENV_KEYS)
        job_id = uuid.uuid4().hex[:12]
        job = {'id': job_id, 'bvid': bvid, 'status': 'queued', 'progress': 0,
               'done': 0, 'total_valid': 0, 'total_raw': 0, 'title': '',
               'log': [], 'result': None, 'error': '', 'created': time.time()}
        with JOBS_LOCK:
            JOBS[job_id] = job
            if len(JOBS) > 30:
                old = sorted(JOBS, key=lambda k: JOBS[k]['created'])[:-30]
                for k in old:
                    del JOBS[k]
        threading.Thread(target=run_job, args=(job_id, bvid, sample_n, keys),
                         daemon=True).start()
        self._send_json({'ok': True, 'job_id': job_id,
                         'mode': 'baidu' if keys else 'lexicon'})

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>B站弹幕情感分析 · 粘贴链接自动识别</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: #0b0e1a; color: #e8eaf2; font-family: "PingFang SC","Microsoft YaHei",system-ui,sans-serif; padding: 22px 28px 48px; max-width: 1060px; margin: 0 auto; }
  h1 { font-size: 28px; font-weight: 700; }
  h1 .pink { color: #fb7299; }
  .sub { color: #8b91a9; margin-top: 8px; font-size: 15px; line-height: 1.7; }
  .badge { display: inline-block; background: #16224a; color: #7ea0ff; font-size: 13px; padding: 4px 12px; border-radius: 999px; margin-top: 10px; }
  .card { background: #12172b; border: 1px solid #1e2440; border-radius: 16px; padding: 20px; margin-top: 20px; }
  .row { display: flex; gap: 10px; flex-wrap: wrap; }
  input[type=text] { flex: 1; min-width: 260px; background: #0d1122; border: 1px solid #2c3352; color: #fff; border-radius: 10px; padding: 13px 16px; font-size: 16px; }
  input[type=text]:focus { outline: none; border-color: #fb7299; }
  select { background: #0d1122; border: 1px solid #2c3352; color: #dfe3f2; border-radius: 10px; padding: 13px 10px; font-size: 15px; }
  .btn { background: #fb7299; border: none; color: #fff; border-radius: 10px; padding: 13px 26px; font-size: 16px; font-weight: 600; cursor: pointer; }
  .btn:hover { background: #e85d87; }
  .btn:disabled { background: #555; cursor: wait; }
  .btn.ghost { background: #1a1f33; border: 1px solid #262c47; color: #dfe3f2; font-weight: 400; }
  .hint { color: #8b91a9; font-size: 13px; margin-top: 10px; line-height: 1.7; }
  .hint b { color: #c8cede; }
  #progressWrap { display: none; }
  .bar-outer { background: #0d1122; border-radius: 999px; height: 12px; overflow: hidden; margin-top: 12px; }
  .bar-inner { background: #fb7299; height: 100%; width: 0%; transition: width .3s; }
  #log { background: #0d1122; border-radius: 10px; padding: 14px 16px; margin-top: 14px; font-size: 13px; line-height: 1.9; color: #aab1cc; white-space: pre-wrap; max-height: 180px; overflow-y: auto; }
  #err { display: none; color: #ffb3c8; background: #2a1530; border: 1px solid #5c2440; border-radius: 10px; padding: 12px 16px; margin-top: 14px; }
  #result { display: none; }
  .verdict { font-size: 22px; font-weight: 700; color: #7ee2a8; }
  .stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; margin-top: 16px; }
  @media (max-width: 700px) { .stats { grid-template-columns: 1fr; } }
  .stat { background: #0d1122; border-radius: 12px; padding: 16px; }
  .stat .n { font-size: 30px; font-weight: 700; }
  .stat .l { color: #8b91a9; font-size: 13px; margin-top: 4px; line-height: 1.6; }
  .pos { color: #4CAF50; } .neu { color: #FFC107; } .neg { color: #F44336; }
  .chart { margin-top: 18px; }
  .chart h3, .samples h3 { font-size: 16px; margin-bottom: 12px; }
  .crow { display: flex; align-items: center; gap: 10px; margin: 8px 0; font-size: 14px; }
  .crow .lab { width: 110px; text-align: right; color: #aab1cc; }
  .crow .track { flex: 1; background: #0d1122; border-radius: 6px; height: 22px; overflow: hidden; }
  .crow .fill { height: 100%; }
  .crow .val { width: 130px; color: #dfe3f2; }
  .hist { display: flex; align-items: flex-end; gap: 3px; height: 110px; margin-top: 8px; }
  .hist .hb { flex: 1; border-radius: 3px 3px 0 0; min-height: 2px; }
  .quote { background: #0d1122; border-left: 3px solid #4CAF50; border-radius: 8px; padding: 12px 16px; margin-top: 10px; font-size: 15px; line-height: 1.7; }
  .quote.bad { border-left-color: #F44336; }
  table { width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 14px; }
  th, td { padding: 9px 8px; border-bottom: 1px solid #1e2440; text-align: left; vertical-align: top; }
  th { color: #8b91a9; font-weight: 500; }
  .tag { display: inline-block; font-size: 12px; padding: 2px 9px; border-radius: 999px; }
  .tag.pos { background: #14331c; color: #7ee2a8; } .tag.neu { background: #332d12; color: #ffd75e; } .tag.neg { background: #3a1518; color: #ff9aa5; }
  .modal { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.65); align-items: center; justify-content: center; z-index: 50; padding: 20px; }
  .modal.open { display: flex; }
  .modal .box { background: #12172b; border: 1px solid #2c3352; border-radius: 16px; padding: 24px; width: 100%; max-width: 480px; }
  .modal input { width: 100%; background: #0d1122; border: 1px solid #2c3352; color: #fff; border-radius: 10px; padding: 11px 14px; font-size: 15px; margin: 6px 0 12px; }
  .modal label { font-size: 14px; color: #aab1cc; }
  .foot { color: #666d85; font-size: 13px; line-height: 1.8; margin-top: 26px; }
</style>
</head>
<body>
<h1>B站弹幕<span class="pink">情感分析</span></h1>
<p class="sub">粘贴 B 站视频链接或 BV 号，自动拉取弹幕、逐条识别积极 / 中性 / 消极，给出占比、置信区间和结论。按老师参考文档 ①～⑧ 的流程：取 cid → 拉弹幕 → 去重过滤 → 等间隔抽样 → 逐条分析 → 统计画图。</p>
<span class="badge" id="modeBadge">正在检测接口状态…</span>

<div class="card">
  <div class="row">
    <input type="text" id="url" placeholder="粘贴 B 站链接，例如 https://www.bilibili.com/video/BV1xVyazfEig">
    <select id="sample" title="分析条数">
      <option value="100" selected>分析 100 条</option>
      <option value="50">分析 50 条</option>
      <option value="20">分析 20 条</option>
    </select>
    <button class="btn" id="go" onclick="start()">开始分析</button>
  </div>
  <div class="hint">也可以只填 BV 号，例如 <b>BV1xVyazfEig</b>。试一试：<a href="#" style="color:#fb7299" onclick="fillDemo();return false;">川西藏着太多宝藏 BV1xVyazfEig</a></div>
  <div id="progressWrap">
    <div class="bar-outer"><div class="bar-inner" id="bar"></div></div>
    <div id="log"></div>
  </div>
  <div id="err"></div>
</div>

<div class="card" id="result">
  <div class="row" style="justify-content:space-between;align-items:center">
    <div><div class="verdict" id="verdict"></div><div class="sub" id="vtitle" style="margin-top:6px"></div></div>
    <div><button class="btn ghost" id="csvBtn">下载明细 CSV</button>
    <button class="btn ghost" onclick="openSettings()">设置百度密钥</button></div>
  </div>
  <div class="stats">
    <div class="stat"><div class="n pos" id="posN"></div><div class="l" id="posL"></div></div>
    <div class="stat"><div class="n neu" id="neuN"></div><div class="l" id="neuL"></div></div>
    <div class="stat"><div class="n neg" id="negN"></div><div class="l" id="negL"></div></div>
  </div>
  <div class="chart"><h3>整体情感占比</h3><div id="bars"></div></div>
  <div class="chart"><h3>逐条情感分分布（-1 消极 → +1 积极）</h3><div class="hist" id="hist"></div>
  <div class="hint">净好评度 <b id="net"></b> · 平均情感分 <b id="avg"></b> · 百度接口 <b id="nsrc"></b></div></div>
  <div class="quote" id="best"></div>
  <div class="quote bad" id="worst"></div>
  <div class="samples"><h3 style="margin-top:18px">样本（前 12 条）</h3><table id="sampleTable"></table></div>
</div>

<div class="card">
  <div class="row" style="justify-content:space-between;align-items:center">
    <b>准确率说明</b><button class="btn ghost" onclick="openSettings()">设置百度密钥</button>
  </div>
  <p class="hint">没填密钥时用<b>本地词典法</b>分析：即时出结果，但弹幕大多只有 2～6 个字，个别短句会误判（例如「没法退后，那就向前吧」曾被百度判消极），中性 0 条也是短文本极化的表现，结论看整体分布不是单条。填入自己的<b>百度智能云「用户评价情感分析」密钥</b>后走百度接口，准确率更高，每条间隔 1 秒，100 条约 2 分钟。密钥只存在你的浏览器里，随请求发给本服务，服务端不保存；<b>不要把老师作业文档里的密钥填到公开网站上</b>。</p>
</div>

<p class="foot">数据来源：B 站公开弹幕接口 comment.bilibili.com；情感接口：百度智能云 sentimentClassify（有密钥时）。同一 IP 每分钟最多 10 次、每天最多 100 次分析，防止额度被刷爆。结果仅供课堂演示参考。</p>

<div class="modal" id="modal"><div class="box">
  <h3 style="margin-bottom:6px">百度智能云密钥（可选）</h3>
  <p class="hint">在百度智能云控制台创建「用户评价情感分析」应用后填入。只保存在你的浏览器 localStorage，不会发给除本服务外的任何地方。</p>
  <label>APP_ID</label><input type="text" id="k_app">
  <label>API_KEY</label><input type="text" id="k_key">
  <label>SECRET_KEY</label><input type="password" id="k_sec">
  <div class="row"><button class="btn" onclick="saveKeys()">保存</button>
  <button class="btn ghost" onclick="clearKeys()">清除密钥</button>
  <button class="btn ghost" onclick="closeSettings()">关闭</button></div>
</div></div>

<script>
let timer = null, jobId = null;
function getKeys(){ try { return JSON.parse(localStorage.getItem('baidu_nlp_keys')||'{}'); } catch(e){ return {}; } }
function fillDemo(){ document.getElementById('url').value = 'https://www.bilibili.com/video/BV1xVyazfEig'; }
function openSettings(){ const k=getKeys(); document.getElementById('k_app').value=k.app_id||''; document.getElementById('k_key').value=k.api_key||''; document.getElementById('k_sec').value=k.secret_key||''; document.getElementById('modal').classList.add('open'); }
function closeSettings(){ document.getElementById('modal').classList.remove('open'); }
function saveKeys(){ localStorage.setItem('baidu_nlp_keys', JSON.stringify({app_id:document.getElementById('k_app').value.trim(), api_key:document.getElementById('k_key').value.trim(), secret_key:document.getElementById('k_sec').value.trim()})); closeSettings(); checkStatus(); alert('已保存到你的浏览器'); }
function clearKeys(){ localStorage.removeItem('baidu_nlp_keys'); closeSettings(); checkStatus(); }
async function checkStatus(){
  try { const r = await fetch('/api/status'); const j = await r.json();
    const mine = getKeys().api_key && getKeys().secret_key;
    document.getElementById('modeBadge').textContent = mine ? '已用你填的百度密钥 · 百度接口分析' : (j.baidu_configured ? '服务器已配百度密钥 · 百度接口分析' : '未填密钥 · 本地词典法分析（可点“设置百度密钥”提高准确率）');
  } catch(e){ document.getElementById('modeBadge').textContent = '本地词典法分析'; }
}
async function readJson(r){
  // SnapDeploy 免费容器休眠时，平台会替它返回一张唤醒页（HTML），而不是我们服务的 JSON。
  // 直接 r.json() 就会报 Unexpected token '<'。先看内容，HTML 就报一句人话。
  const text = await r.text();
  const ct = (r.headers.get('content-type') || '');
  if(!ct.includes('json')){
    throw new Error('服务器正在唤醒（免费容器休眠后第一次访问会这样），请刷新页面，等 1 分钟左右再点一次“开始分析”。');
  }
  return JSON.parse(text);
}
async function start(){
  const url = document.getElementById('url').value.trim();
  if(!url){ alert('先粘贴 B 站链接或 BV 号'); return; }
  document.getElementById('go').disabled = true;
  document.getElementById('err').style.display = 'none';
  document.getElementById('result').style.display = 'none';
  document.getElementById('progressWrap').style.display = 'block';
  document.getElementById('log').textContent = '正在提交…';
  try {
    let j;
    try {
      const r = await fetch('/api/analyze', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({url, sample_n: parseInt(document.getElementById('sample').value), keys: getKeys()})});
      j = await readJson(r);
    } catch(e) {
      // 唤醒页导致的失败：等 5 秒自动重试一次，容器这会儿一般已经醒了
      if(e.message.indexOf('正在唤醒') >= 0){
        document.getElementById('log').textContent = '服务器正在唤醒，5 秒后自动重试一次…';
        await new Promise(res => setTimeout(res, 5000));
        const r2 = await fetch('/api/analyze', {method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({url, sample_n: parseInt(document.getElementById('sample').value), keys: getKeys()})});
        j = await readJson(r2);
      } else { throw e; }
    }
    if(!j.ok) throw new Error(j.error || '提交失败');
    jobId = j.job_id;
    document.getElementById('csvBtn').onclick = () => { window.open('/api/csv?id='+jobId, '_blank'); };
    if(timer) clearInterval(timer);
    timer = setInterval(poll, 1500); poll();
  } catch(e){
    document.getElementById('err').style.display = 'block';
    document.getElementById('err').textContent = e.message;
    document.getElementById('go').disabled = false;
  }
}
function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function poll(){
  if(!jobId) return;
  let j;
  try {
    const r = await fetch('/api/job?id='+jobId); j = await readJson(r);
  } catch(e) {
    clearInterval(timer);
    document.getElementById('err').style.display='block';
    document.getElementById('err').textContent = e.message;
    document.getElementById('go').disabled=false; return;
  }
  if(!j.ok){ clearInterval(timer); document.getElementById('err').style.display='block'; document.getElementById('err').textContent=j.error; document.getElementById('go').disabled=false; return; }
  const job = j.job;
  document.getElementById('bar').style.width = job.progress + '%';
  document.getElementById('log').textContent = (job.log||[]).join('\n');
  document.getElementById('log').scrollTop = 1e6;
  if(job.status === 'done'){ clearInterval(timer); show(job.result); document.getElementById('go').disabled=false; }
  if(job.status === 'error'){ clearInterval(timer); document.getElementById('err').style.display='block'; document.getElementById('err').textContent = job.error || '分析失败'; document.getElementById('go').disabled=false; }
}
function show(r){
  document.getElementById('result').style.display = 'block';
  document.getElementById('verdict').textContent = r.verdict;
  document.getElementById('vtitle').textContent = '《' + r.title + '》 · ' + r.bvid + ' · 有效样本 ' + r.total + ' 条（原始弹幕 ' + r.total_raw + ' 条）';
  document.getElementById('posN').textContent = (r.p_pos*100).toFixed(1) + '%';
  document.getElementById('posL').textContent = '积极（好评）' + r.pos + ' 条 · 95%区间 [' + (r.lo_p*100).toFixed(1) + '%, ' + (r.hi_p*100).toFixed(1) + '%]';
  document.getElementById('neuN').textContent = (r.p_neu*100).toFixed(1) + '%';
  document.getElementById('neuL').textContent = '中性 ' + r.neu + ' 条';
  document.getElementById('negN').textContent = (r.p_neg*100).toFixed(1) + '%';
  document.getElementById('negL').textContent = '消极（差评）' + r.neg + ' 条 · 95%区间 [' + (r.lo_n*100).toFixed(1) + '%, ' + (r.hi_n*100).toFixed(1) + '%]';
  document.getElementById('net').textContent = (r.net>=0?'+':'') + r.net.toFixed(1) + ' 个百分点';
  document.getElementById('avg').textContent = (r.avg>=0?'+':'') + r.avg.toFixed(3);
  document.getElementById('nsrc').textContent = r.n_baidu + ' 条 / 词典 ' + r.n_lexicon + ' 条';
  const rows = [['积极（好评）', r.p_pos*100, r.pos, '#4CAF50'], ['中性', r.p_neu*100, r.neu, '#FFC107'], ['消极（差评）', r.p_neg*100, r.neg, '#F44336']];
  document.getElementById('bars').innerHTML = rows.map(x => '<div class="crow"><div class="lab">'+x[0]+'</div><div class="track"><div class="fill" style="width:'+x[1].toFixed(1)+'%;background:'+x[3]+'"></div></div><div class="val">'+x[1].toFixed(1)+'%（'+x[2]+' 条）</div></div>').join('');
  const mx = Math.max.apply(null, r.hist_bins.concat([1]));
  document.getElementById('hist').innerHTML = r.hist_bins.map((c,i) => { const mid=-1+(i+0.5)*0.1; const col = mid>0.05?'#4CAF50':(mid<-0.05?'#F44336':'#FFC107'); return '<div class="hb" title="'+mid.toFixed(1)+'：'+c+' 条" style="height:'+(c/mx*100).toFixed(1)+'%;background:'+col+'"></div>'; }).join('');
  document.getElementById('best').textContent = '最积极 ' + (r.best.score>=0?'+':'') + r.best.score.toFixed(2) + '　置信度 ' + r.best.confidence.toFixed(2) + '　「' + r.best.text + '」';
  document.getElementById('worst').textContent = '最消极 ' + (r.worst.score>=0?'+':'') + r.worst.score.toFixed(2) + '　置信度 ' + r.worst.confidence.toFixed(2) + '　「' + r.worst.text + '」';
  const tag = l => l==='积极' ? '<span class="tag pos">积极</span>' : (l==='中性' ? '<span class="tag neu">中性</span>' : '<span class="tag neg">消极</span>');
  document.getElementById('sampleTable').innerHTML = '<tr><th>#</th><th>弹幕</th><th>情感</th><th>情感分</th><th>来源</th></tr>' + r.sample_rows.map((x,i) => '<tr><td>'+(i+1)+'</td><td>'+esc(x.text)+'</td><td>'+tag(x.label)+'</td><td>'+(x.score>=0?'+':'')+x.score.toFixed(2)+'</td><td>'+(x.source==='baidu'?'百度':'词典')+'</td></tr>').join('');
  document.getElementById('result').scrollIntoView({behavior:'smooth'});
}
checkStatus();
</script>
</body>
</html>
"""

if __name__ == '__main__':
    port = int(os.environ.get('PORT', '8000'))
    server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    print('B站弹幕情感分析已启动：http://127.0.0.1:%d （百度密钥已配置：%s）'
          % (port, '是' if ENV_KEYS_CONFIGURED else '否，未填则用本地词典法）'))
    server.serve_forever()
