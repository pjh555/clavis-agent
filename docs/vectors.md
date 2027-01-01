# 记忆向量索引

已有的 `memory recall` 保持本地词项匹配。`memory semantic` 让聊天模型重排有限候选。新增 `memory vector` 对指定 Agent 和命名空间的有效向量做精确余弦检索，可以查到较早的记录。三种查询独立使用。索引由宿主显式构建，普通写入、提炼审批和检索均不会触发批量编码。

## 离线运行

将这一项合入守护进程配置并重启。

```json
{"memory":{"enabled":true,"vector":{"enabled":true}}}
```

在 Linux 包根目录测试一条记录。

```sh
./bin/clavisctl memory write '{"namespace":"demo","key":"构建","value":"Rust 项目使用 Cargo 编译"}'
./bin/clavisctl memory index '{"namespace":"demo","batch_size":16}'
./bin/clavisctl memory vector '{"namespace":"demo","query":"Cargo","limit":1}'
```

- `index` 按键名顺序提取当前索引尚未覆盖的有效记录，每批 1–32 条，默认 16 条，键和值合计最多 96 KiB。只处理匹配的 `agent_id` 和显式的 `namespace`。若 `more=true`，再次运行同一命令。最终可重复执行，未变动时返回 `indexed=0`。本地编码器使用 1024 维字符二元和三元特征，擅长匹配中英文近似拼写，跨语言同义词需要合适的嵌入模型。
- `vector` 接受最多 4096 字节的查询。返回 `items` 中的原始记录和 `cosine`，由高到低排列，同分时按键名排序。`limit` 上限为 `memory.max_items`，默认 4。当前编码空间没有有效索引时，返回空集和 `encoded=false`。检索按命名空间线性扫描，每次只保留前 k 项，适用于单用户小型记忆库。
- `./bin/clavisctl memory unindex '{"namespace":"demo"}'` 清空该范围内所有模型生成的向量，保留记忆正文，同时使早先发起的索引写回失效。若需要删除正文，使用 `memory forget` 并指定 `key` 和 `namespace`。
- 相应的 HTTP 入口为 `POST /v1/memory/index`、`/v1/memory/vector`、`/v1/memory/unindex`。嵌入式 API 为 `Harness::vector_memory("index" | "vector", body).await` 和 `Harness::memory("unindex", body)`。这三个操作只提供给受信任宿主。

## 使用稠密嵌入服务

希望检索同义改写时，可配置支持浮点数组的嵌入服务。下面的地址和模型名需要按实际部署替换。服务无需密钥时省略 `api_key_env`。

```json
{
  "memory": {
    "enabled": true,
    "auto_recall": false,
    "vector": {
      "enabled": true,
      "endpoint": "http://127.0.0.1:8000/v1/embeddings",
      "model": "replace-with-embedding-model",
      "api_key_env": "CLAVIS_EMBEDDING_KEY",
      "threshold": 0.5,
      "auto_recall": false
    }
  }
}
```

地址和模型名必须成对配置。远端使用 HTTPS，数字回环 IP 可使用 HTTP。禁止 URL 中的凭据、查询串和片段，不跟随跳转，不使用环境代理。一次请求最长 15 秒，响应最多 4 MiB。输入是 `model`、字符串数组 `input` 和 `encoding_format="float"`。使用 `data[].index` 还原顺序，拒绝重复、遗漏、非有限值、零长度、零范数、超过 4096 维或同批维度不一致的向量。

**数据范围**　建立远程索引时，服务将收到本批每条记忆的键、换行符和值。查询时服务收到查询原文。向量会持久化到本机 SQLite，应按敏感数据保护。凭据标记过滤不能识别所有私密文本。索引请求在模型调用前后均检查读取权限，在同一事务复核整批记录的版本和有效期。完整记录更改、固定状态变化和删除使相关向量失效。过期记录立即退出查询，执行过期清理才会删除对应的向量行。

每条记忆只存一份向量。更换地址或模型名后需要重新运行 `index`。服务在原地址以同名替换权重时，应先清空索引再重建。相似度阈值取 0 到 1，本地默认 0.15，嵌入服务默认 0.5，请根据具体模型调整。

## 在聊天中召回

同时开启 `memory.auto_recall` 和 `memory.vector.auto_recall`。再用 `./bin/clavisctl chat-memory demo 如何编译` 明确选择命名空间。必须已经有索引，而且当前权限允许立即读取。远程模式会向嵌入服务发送本轮用户提示。未指定命名空间的普通聊天、空索引和需要审批的读操作都不会自动发送。

同一进程内的当前回合可复用相同问题的向量，检查点不缓存该向量。读取时在一次数据库加锁期间执行词项和向量排序，按倒数排名融合，键名精确匹配优先。编码失败、超出 3 秒或维度不匹配时沿用词项结果。只在上下文剩余预算内附加键值，并标记为不可信数据。`recall_memory` 工具仍按本地词项读取，不会自动触发远程编码。

对应实现位于 `src/memory/encoder.rs`、`src/memory/vector.rs` 和 `src/store/memory/vectors.rs`。运行 `cargo test --locked --test vectors` 可复验跨重启、权限拒绝、并发遗忘和清空、乱序响应、模型请求中的显式召回。
