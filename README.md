## 免责声明

- 本工具只做**格式转换**：把你在浏览器里本来就能看到的内容整理成 EPUB，供个人离线阅读。
- 转换产出的 `.html` / `.epub` 是他人作品的复制件，**著作权属于原作者**。请勿传播、公开发布或用于商业用途；部分作者在作品页明确禁止下载，请尊重其意愿。

## 安装

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

仅用标准库之外的三件套：`requests`（抓取）、`lxml`（解析/清洗 HTML）、`pillow`（生成封面，可选）。

## 用法

```powershell
# 最常用：传作品链接或 work id
python ao3_epub.py https://archiveofourown.org/works/22024633
python ao3_epub.py 22024633 -o D:\Books

# 一次多本
python ao3_epub.py 22024633 1234567 7654321 -o D:\Books

# 需要登录才可见的作品：传 Cookie
python ao3_epub.py 22024633 --cookie "_otwarchive_session=...; view_adult=true"
python ao3_epub.py 22024633 --cookie-file cookie.txt

# 本机网络被 Cloudflare 拦截时：先把页面另存为 HTML，再从本地文件转换
python ao3_epub.py --from-html saved.html 22024633

# AO3 官方「Download → HTML」下载的单文件：直接丢进来即可（格式自动识别）
python ao3_epub.py Undefined_Variable.html
python ao3_epub.py downloads\*.html          # 批量
python ao3_epub.py 22024633 extra_work.html  # 链接和本地文件可以混用

# 其它开关
python ao3_epub.py 22024633 --no-cover --no-images --overwrite
python ao3_epub.py 22024633 --debug-dir debug   # 保存抓取到的原始 HTML 便于排查
```

输出文件名规则：`{作品名} - {作者}.epub`，默认放在 `downloads\`，重名时自动加 ` (2)`、` (3)`。

本地 HTML 路径按**当前目录**解析：文件在 `downloads\` 里就要写 `downloads\xxx.html`（写错的路径会提示「文件不存在」，并提示 `downloads\` 下的同名文件）；`downloads\*.html` 这类通配符由程序自己展开，PowerShell 传不进展开结果也不影响。