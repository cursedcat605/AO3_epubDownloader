## 免责声明

- 本工具只做**格式转换**：把你在浏览器里本来就能看到的内容整理成 EPUB，供个人离线阅读。
- 转换产出的 `.html` / `.epub` 是他人作品的复制件，**著作权属于原作者**。请勿传播、公开发布或用于商业用途；部分作者在作品页明确禁止下载，请尊重其意愿。
- 因此本仓库的 `.gitignore` 排除了 `downloads/`、`*.html`、`*.epub`，请勿强行提交这些文件。
- 请控制请求频率（默认 `--delay 1.2` 秒），不要给 AO3 服务器造成负担。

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

## 转换 AO3 下载版 HTML

AO3 作品页右上角的 `Download → HTML` 会存出一个自带排版的单文件 HTML（`<style>` + `div#preface` + `div#chapters` + `div#afterword`）。程序会自动识别这种格式，**无需**再传作品链接或 `--from-html`：

```powershell
python ao3_epub.py Undefined_Variable.html
python ao3_epub.py "D:\AO3\*.html" -o D:\Books --overwrite
```

自动识别规则：页面里存在 `div#chapters` 且 `div#preface` 带 `dl.tags` 即判定为下载版；否则按「浏览器另存页」走旧路径（`--from-html` 依然可用，两种格式都能吃）。

转换后的保留情况：

| 内容 | 处理方式 |
| --- | --- |
| 标题 / 作者 / 语言 / 系列 | 原文值，系列写入 `belongs-to-collection` + `group-position` |
| Tags | 按 Rating / Archive Warning / Fandom / Relationship / Characters / Additional Tags 分组，平铺成 `dc:subject`，并在文前页分组显示 |
| 统计 | Published / Completed / Words / Chapters 等原样进入文前页 |
| 作品摘要 · Summary、作品注释 · Notes | 保留 `blockquote.userstuff` 结构与内部排版 |
| 每章正文 | 逐字保留，`em`/`strong`/`hr`/`center`/内链锚点/图片等原样 |
| 本章摘要 · Chapter Summary | 保留（若原文有） |
| 本章注释 · Chapter Notes | 保留，并保留 "See the end of the chapter for notes" 跳转链接 |
| 章末注释 · Chapter End Notes | 保留为章末独立区块，`#endnotesN` 锚点自动加章节前缀避免跨章冲突 |
| 后记 · Afterword | 生成 `afterword.xhtml`，并加入 `<spine>` 与 landmarks |
| 原文 `<style>` 排版 | 去掉模板外壳规则（`p.message`、`.meta h1`…）与远程 `url()` 后并入 `style.css`，作者 workskin 的字号/字体/颜色等生效 |

已知限制：

- 下载版 HTML 不含插图，图片只能走在线抓取路径（`--no-images` 可显式关闭）。
- 源码里被 AO3 双重转义的标题（如 `Chapter 5: static_cast&lt;human&gt;`）保持原样，与网页显示一致。
- 空段落 `<p></p>`、`div.notranslate` 等模板残留一律保留，因为它们本身参与行距排版。
- 章节数少于 `Chapters: N/M` 里的 `M` 时会提示可能缺章。


## 关于 Cloudflare

AO3 前面挂着 Cloudflare。直连若被判定为机器人，`requests` 会拿到 `403` + "Shields are up!" 挑战页。程序会检测到这种情况并抛出 `BlockedError`（退出码 `2`），此时有三条路：

1. 加 `--cookie`：把浏览器里登录后的 Cookie 复制过来。
2. 加 `--from-html`：在浏览器中打开作品页（建议 `?view_full_work=true`），`Ctrl+S` 存成 HTML，再用本地文件转换。
3. 换网络环境（代理 / 家庭宽带）重试。

本项目中的成品 [Broken Parts](downloads) 就是走第 2 条路生成的，源页面保留在 `downloads\source_22024633.html` 作为回归测试样本。

## 依赖说明

| 包 | 用途 | 缺失后果 |
| --- | --- | --- |
| `requests` | 抓取作品页与插图 | 必需 |
| `lxml` | HTML 解析与清洗 | 必需 |
| `pillow` | 生成封面、webp 转 png | 缺则自动跳过封面 |

## 文件结构

```
ao3_epub.py                     # 全部逻辑（抓取 → 解析 → 清洗 → 打包 EPUB）
requirements.txt
.gitignore                      # 忽略 downloads/、*.html、*.epub、.venv
Undefined_Variable.html         # AO3 Download → HTML 样本（42 章，本地保留，不入库）
downloads\
    Broken Parts - A_Fool_in_Love.epub
    Undefined Variable - Dark_Nation.epub
    source_22024633.html        # 浏览器导出的源页面（--from-html 输入）
```

EPUB 内部结构：

```
mimetype
META-INF\container.xml
OEBPS\content.opf
OEBPS\nav.xhtml                 # EPUB 3 目录 + landmarks
OEBPS\toc.ncx                   # EPUB 2 兼容目录
OEBPS\css\style.css
OEBPS\images\cover.jpg
OEBPS\text\cover.xhtml
OEBPS\text\titlepage.xhtml      # 文前信息（tags/摘要/注释/统计）
OEBPS\text\contents.xhtml       # 可见目录页
OEBPS\text\chapterNNN.xhtml     # 55 章正文
OEBPS\text\afterword.xhtml      # 后记（下载版 HTML 才有）
```



