# 人脸识别 · 年龄 / 性别 / 表情（教学演示）

按参考截图样式做的在线人脸识别网页，接口沿用飞桨代码里的百度智能云人脸识别逻辑：
`AipFace(APP_ID, API_KEY, SECRET_KEY).detect(image, 'BASE64', {'face_field': 'age,gender,beauty,expression', 'max_face_num': 10})`，
性别/表情中文映射与原代码一致（另补了实测会出现的 `expression='none'` → 无表情）。

## 功能
- 拖拽或点击上传 JPG/PNG，自动识别（大图自动缩到最长边 1920 再发）
- 左侧图片上画人脸框（男蓝、女粉）+「第N张 男/女」标签
- 右侧逐张显示年龄、性别、颜值、表情
- 右上角：接口状态、设置（填自己的百度密钥，存浏览器 localStorage，服务端不保存）、清空
- 常见错误中文提示（无脸、QPS 超限、今日次数用完、密钥错误等）

## 本地运行（零依赖）
```bash
# 方式一：密钥放环境变量
BAIDU_APP_ID=你的AppID BAIDU_API_KEY=你的APIKey BAIDU_SECRET_KEY=你的SecretKey python3 app.py
# 方式二：不设环境变量，打开网页后在「设置」里填
python3 app.py
# 打开 http://127.0.0.1:8000
```
装了官方 SDK（`pip install baidu-aip`）就走 `AipFace`；没装则走等价 REST 调用，逻辑字段相同。

## 部署上线
- 任意能跑 Python/Docker 的平台：用本目录 `Dockerfile`，平台环境变量里填 `BAIDU_APP_ID / BAIDU_API_KEY / BAIDU_SECRET_KEY`，端口读 `PORT`（默认 8000）。
- **不要把真实密钥写进代码或提交到公开仓库**；公开部署时任何人都能用你的额度，建议只在课堂演示时开，或让使用者在「设置」里填自己的密钥（服务器不设环境变量即可）。
- 百度人脸识别免费额度有每日次数和 QPS 限制，超限时页面会给出中文提示。

## 文件
- `app.py` — 全部代码（前端页面 + 后端接口，单文件）
- `Dockerfile` / `requirements.txt` / `.env.example`
