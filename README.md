# OpenList Downloader

一个不依赖 OpenList 内置搜索引擎的递归搜索与下载工具。

## 为什么要写这个脚本

一些 OpenList 站点的网页搜索依赖 Meilisearch。当站点的搜索索引没有正确配置、索引服务异常，或者前端搜索接口返回错误时，网页上的搜索框就无法正常工作，但目录浏览和文件访问可能仍然可用。

这个脚本改用 OpenList 的公开目录接口 `POST /api/fs/list`：

1. 从指定定位路径开始递归读取可访问目录；
2. 在本地按文件名和完整路径进行大小写不敏感的关键词匹配；
3. 保留所有匹配结果，而不是只返回一个文件；
4. 需要下载时，通过用户侧的 `POST /api/fs/get` 提取 OpenList 前端使用的临时 `raw_url`；
5. 可以显示临时链接供手动下载，也可以调用本机 `curl` 进行断点续传。

脚本不调用管理员专用的 `/api/fs/link`，也不会绕过站点权限。没有权限的目录会默认跳过；如果目标文件本身受保护，仍然需要站点密码、JWT 或其他合法权限。

## 环境要求

- Python 3.10 或更高版本；
- 仅使用 Python 标准库，不需要安装第三方包；
- 使用 curl 下载时，需要系统中存在 `curl`。

## 交互式使用

直接运行脚本即可依次输入网站、关键词和定位路径：

```bash
python3 openlist_search.py
```

程序会依次询问：

1. OpenList 网站 URL；
2. 搜索关键词；
3. 搜索定位路径，默认是 `/`；
4. 下载操作：只查看结果、手动下载，或使用 curl 下载；
5. 要处理的结果编号，例如 `1`、`1,3`、`1-3` 或 `all`。

交互式模式默认只显示文件，不显示目录。curl 下载默认保存到当前目录的 `download/` 文件夹。

## 命令行使用

普通搜索：

```bash
python3 openlist_search.py https://example.com "关键词"
```

限定定位路径可以显著减少遍历范围：

```bash
python3 openlist_search.py \
  https://example.com "关键词" \
  --root '/资源目录/子目录' \
  --files-only
```

提取并显示所有匹配文件的临时下载链接：

```bash
python3 openlist_search.py \
  https://example.com "关键词" \
  --files-only --links
```

直接用 curl 下载指定结果：

```bash
python3 openlist_search.py \
  https://example.com "关键词" \
  --files-only \
  --download-method curl \
  --select 1,3 \
  --download-dir download
```

使用 `--download` 会在搜索结果后交互选择“手动下载”或“curl 下载”：

```bash
python3 openlist_search.py \
  https://example.com "关键词" \
  --files-only --download
```

也可以显式进入交互式模式：

```bash
python3 openlist_search.py --interactive
```

## 缓存索引

遍历结果可以保存为 JSONL 缓存，之后搜索时不必重新遍历目录：

```bash
python3 openlist_search.py \
  https://example.com "关键词" \
  --cache index.jsonl

python3 openlist_search.py \
  https://example.com "另一个关键词" \
  --from-cache --cache index.jsonl
```

临时下载链接不会写入缓存，因为它们通常会过期。使用 `--links` 或下载模式时，脚本会重新请求最新链接。

## 认证、错误和调试

需要 JWT 时，可以通过参数传入，或设置 `OPENLIST_TOKEN` 环境变量：

```bash
python3 openlist_search.py \
  https://example.com "关键词" \
  --token "$OPENLIST_TOKEN"
```

也可以用 `--password` 提供目录元信息密码。

默认行为是：

- 跳过无权限或受保护目录；
- 不输出目录遍历进度；

排查站点问题时，可以改为严格模式并显示遍历进度：

```bash
python3 openlist_search.py \
  https://example.com "关键词" \
  --strict-errors --show-crawl
```

## 注意事项

- `raw_url` 是站点生成的临时签名链接，可能在一段时间后失效；失效后重新运行 `--links` 或下载命令即可获取新链接。
- 不要把带有 `sign`、`token` 或类似参数的临时链接提交到 Git 仓库或公开分享。
- 请只搜索和下载你有权访问、保存和使用的资源，并遵守站点规则及适用法律。

## License

This project is licensed under the [MIT License](LICENSE).
