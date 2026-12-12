# 口述史匿名摘编服务

边收口述史转写稿、边按段读取匿名正文并挑选摘录的服务。只有标准库，无需
安装依赖；`docker compose up` 即可启动。

## 启动

```bash
docker compose up --build          # http://localhost:8000
# 或本地直接运行：
python3 -m app.server              # 同样监听 8000 端口
```

## 输入格式

```xml
<transcript>
  <p>记者：<persName ref="#lin">老林</persName>，您好。</p>
  <p><persName ref="#lin2">林师傅</persName>点了点头。</p>
  <p>另一位是<persName ref="#zhao">赵老师</persName>。</p>
  <link xml:id="L1" target="#lin #lin2"/>
  <p>后来<persName ref="#lin">老林</persName>又提起<persName ref="#zhao">赵老师</persName>。</p>
</transcript>
```

- 根元素下只有 `<p>` 和空的 `<link xml:id=… target="#a #b"/>`。
- `<p>` 内只允许文字和 `<persName ref="#a">表面称呼</persName>`；表面称呼
  一律丢弃，正文按当前化名重新渲染。
- 各 ref 按正文中**首次出现**的顺序分配固定化名（人物1、人物2……）。直接
  或间接被启用中的 `<link>` 连在一起的 ref，共用其中最早出现者的化名。

## 化名与版本

- 每个 `<p>` 一闭合就分配段号并写盘，编辑立即可以按段号读取匿名正文和
  当前版号。
- 某段的匿名正文一旦变化（因为后文才出现的 `<link>` 合并了两个人，或编辑
  停用/恢复了关系），该段版号加一并自动撤出摘录；其他段落不受影响。
- 选入摘录时必须带上当时看到的版号。版号过期返回 409 `stale_version`，
  必须重新读取新版号再选；即使化名后来改回原样，旧版号也不会复活。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/sessions` | 新建会话，返回 `{"id"}` |
| POST | `/sessions/{id}/chunks` | 发送原始 UTF-8 XML 字节（可任意分块、可 chunked） |
| GET | `/sessions/{id}` | 状态（`open` / `finalized` / `error`） |
| GET | `/sessions/{id}/paragraphs` | 全部段落（段号、匿名正文、版号、是否入选） |
| GET | `/sessions/{id}/paragraphs/{n}` | 单段 |
| POST | `/sessions/{id}/paragraphs/{n}/select` | `{"version": v}` 凭当前版号选入 |
| POST | `/sessions/{id}/paragraphs/{n}/deselect` | 撤出摘录 |
| GET | `/sessions/{id}/links` | 关系列表（`id`、`target`、`active`） |
| POST | `/sessions/{id}/links/{rel}/disable` | 停用关系 |
| POST | `/sessions/{id}/links/{rel}/enable` | 恢复关系 |
| POST | `/sessions/{id}/finish` | 收尾，按段号顺序返回入选匿名段落 |
| DELETE | `/sessions/{id}` | 删除会话 |

`POST /chunks` 返回本次调用产生的段落（新建或换版）。若 XML 出错或断尾，
当次与后续调用都返回 400（`malformed_xml` / `truncated_xml`）；`/finish`
同样报错，且所有摘录决定作废。

```bash
SID=$(curl -s -X POST localhost:8000/sessions | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s -X POST --data-binary @transcript.xml localhost:8000/sessions/$SID/chunks
curl -s localhost:8000/sessions/$SID/paragraphs/1
curl -s -X POST -d '{"version":1}' localhost:8000/sessions/$SID/paragraphs/1/select
curl -s -X POST localhost:8000/sessions/$SID/finish
```

## 保证

- **分块无关**：按字节、按网络块或整块发送，段落、化名、版号、关系与
  最终摘录完全一致。服务在安全边界（普通内容处）插入空注释迫使 expat
  立即派发已完成的构造，所以恰好在块边界闭合的段落马上可读。
- **内存不随段数增长**：段落正文存放在会话私有的 SQLite 文件中（小页缓存），
  内存里只保留与人物数、关系数相关的图结构和当前正在写的段落。
- 测试：`python3 -m unittest discover -s tests -v`
