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
| POST | `/sessions/{id}/annotations/chunks` | 发送标注 JSON 字节（可任意分块）；附 `?from=k` 从第 k 段起重传 |
| POST | `/sessions/{id}/annotations/finish` | 宣告标注传完；断尾返回 400 `truncated_annotation` |
| GET | `/sessions/{id}/evaluation` | 共指评测：两类对数、各一个示例、是否正式结果 |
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

## 共指评测

标注员可以另传一份人工共指编号，核对模型在哪些地方认错了人。模型稿仍走
`/chunks`（XML），人工标注走 `/annotations/chunks`（UTF-8 JSON）。两路各自
任意分块、交错上传均可，谁先传完都行；某段的 `<p>` 与对应内层数组都闭合，
该段即计入评测。

```json
[[1, 2, 1], [], [2]]
```

- 顶层数组第 i 项对应第 i 段；内层数组按段内 `<persName>` 的顺序给出人物
  编号（整数），同一个人全篇同号，编号不必连续。
- 任意两处称呼构成一对（跨段也算）：**化名相同而人工编号不同**是误并
  （`false_merges`），**人工编号相同而化名不同**是漏并（`missed_merges`）。
- 新增或启停 `<link>` 后，评测立即按当前化名重算，无需重传。

`GET /sessions/{id}/evaluation` 返回：

```json
{
  "state": "final",
  "xml": {"state": "finalized", "paragraphs": 3},
  "annotations": {"state": "complete", "paragraphs": 3, "evaluated": 3},
  "false_merges": {
    "pairs": 1,
    "example": {"first": {"paragraph": 1, "mention": 2},
                "second": {"paragraph": 3, "mention": 1}}
  },
  "missed_merges": {"pairs": 0, "example": null}
}
```

- 每类对数非零时各给一个示例，标出两处称呼的段号（`paragraph`）和段内
  序号（`mention`，按 `<persName>` 顺序从 1 数）。
- 只有两路都收尾成功（XML 经 `/finish` 收尾、标注文档闭合并与转写段数
  相符），`state` 才是 `final` 的正式结果，否则是 `partial` 过渡结果。
- 标注出错、断尾、段数或每段称呼数与原稿不符时返回 400，错误体带
  `resume_from`：从该段起重传数组即可（`?from=k`，`from=1` 即从头）。
  该段起的统计已撤销，重传后自动重算；出错后不带 `?from=` 继续发字节
  返回 409 `annotation_restart_required`。
- XML 出错或断尾则评测作废：`/evaluation` 返回 409 `evaluation_void`。
- `/finish` 之后仍可重传标注；原摘编 API 与选段不受影响。

```bash
curl -s -X POST --data-binary @annotations.json "localhost:8000/sessions/$SID/annotations/chunks"
curl -s localhost:8000/sessions/$SID/evaluation
# 出错后按提示重传（可从头）：
curl -s -X POST --data-binary @annotations.json "localhost:8000/sessions/$SID/annotations/chunks?from=1"
```

## 保证

- **分块无关**：按字节、按网络块或整块发送，段落、化名、版号、关系与
  最终摘录完全一致。服务在安全边界（普通内容处）插入空注释迫使 expat
  立即派发已完成的构造，所以恰好在块边界闭合的段落马上可读。
- **内存不随段数增长**：段落正文存放在会话私有的 SQLite 文件中（小页缓存），
  内存里只保留与人物数、关系数相关的图结构和当前正在写的段落。
- **评测内存有界**：评测只在内存中保留 (引用 × 人工编号) 的计数格，提及
  明细与标注数组都落在会话 SQLite 里；进程内存不随段数或两路进度差增长。
- 测试：`python3 -m unittest discover -s tests -v`
