# 自用影视仓 / TVBox 配置接口

一个**只给自己用**的配置聚合仓库：从多个公开源拉配置 → 过滤公告/推广/广告站 → 生成一份干净的多仓订阅 + 一份单仓聚合，每 6 小时由 GitHub Actions 自动更新。

- 不需要服务器，不需要 pip 依赖（脚本只用 Python 标准库），每天 0 成本
- 任何一个源挂了都不影响整体；**全部挂了会保留上一次的可用结果，绝不刷成空文件**
- 多仓里的地址**直接指向上游**，你自己的仓库只托管「索引」这一个文件——换域名、换托管都只需在 App 里改一处
- 单仓源没写 `jar` 的站点，会自动继承该源的全局 `spider`，合并后不会大面积失效
- `./jar/xxx.jar` 这类相对路径会按「源配置的地址」补全成绝对地址，聚合后不会因为找不到 jar 而白屏

---

## 一、目录结构

```
.
├── config/sources.json           # 上游源列表（主地址 + 备用地址，按顺序试）
├── config/filters.json           # 过滤规则（公告/推广站、广告域名）
├── scripts/update.py             # 更新脚本（零依赖）
├── .github/workflows/update.yml  # 定时任务
└── output/
    ├── multi.json                # 多仓订阅  ← App 里填这个
    ├── single.json               # 单仓聚合（备用地址）
    ├── status.json               # 每个源的成败明细
    ├── cache.json                # 上次成功抓到的条目（源临时挂了用它兜底）
    └── shield.json               # 状态徽章数据
```

---

## 二、5 分钟上线

1. 新建一个 GitHub 仓库，**Public**（私有仓的 raw 地址要带 token，App 填不了）。
2. 把本目录所有文件传上去（网页上传即可，注意 `.github` 目录也要传）。
3. 进仓库 `Settings → Actions → General`，确认允许 Workflow。
4. 进 `Actions → Update Config → Run workflow` 手动跑一次，等 1~2 分钟。
5. 回到仓库，`output/multi.json` 有内容了就成功。

然后拿到你的地址：

```
https://raw.githubusercontent.com/<用户名>/<仓库名>/main/output/multi.json
```

---

## 三、国内访问（三选一）

`raw.githubusercontent.com` 国内时通时不通，给地址套一层加速前缀即可：

| 方式 | 地址写法 | 说明 |
| --- | --- | --- |
| ghproxy（最省事） | `https://ghproxy.net/https://raw.githubusercontent.com/<user>/<repo>/main/output/multi.json` | 公共加速，偶尔会换域名 |
| jsDelivr | `https://cdn.jsdelivr.net/gh/<user>/<repo>@main/output/multi.json` | 有缓存，更新后可能要等一会儿 |
| 自建 Cloudflare Worker（最稳） | `https://你的worker.workers.dev/multi.json` | 见下 |

自建 Worker（免费，不怕公共加速跑路）：

```js
export default {
  async fetch(req) {
    const u = new URL(req.url);
    const target = "https://raw.githubusercontent.com/<user>/<repo>/main/output" + u.pathname;
    const r = await fetch(target, { cf: { cacheTtl: 300 } });
    return new Response(r.body, {
      status: r.status,
      headers: { "content-type": "application/json; charset=utf-8", "access-control-allow-origin": "*" }
    });
  }
};
```

**App 里怎么填**：设置 → 配置地址 → 粘贴 `multi.json` 的地址 → 确定 → 等它加载出仓库列表。
如果多仓加载失败，改用 `single.json` 的地址兜底。

---

## 四、关于开屏广告

先分清来源，再对症：

1. **客户端自带的**：市面上「内置影视仓 / 内置 OK 影视 / XX 修改版」这类二次打包 APK，开屏广告大多写死在 App 里，**改配置没用**。换官方原版（影视仓官方版 / TVBox / OK影视）即可。
2. **接口里的公告站**：`api` 是 `csp_Notice`、`csp_Config`、`csp_Push`、`csp_Market` 的站点，进 App 会在首页弹全屏公告图——这就是很多人说的「接口开屏广告」。本仓库在 `config/filters.json` 里默认拉黑。
3. **WebView 里的广告域名**：已合并进 `single.json` 的 `ads` 黑名单（`hm.baidu.com`、`cnzz.com` 等）。

所以：**干净的官方客户端 + 本仓库的配置**，三层一起才彻底。如果你换了自己的配置还有开屏，那一定是 APK 自己的。

---

## 五、日常维护

- **加源 / 换源**：改 `config/sources.json`，push 后自动触发一次更新。
  ```json
  { "id": "mysource", "name": "我的源", "urls": ["主地址", "备用地址"] }
  ```
- **改过滤规则**：改 `config/filters.json`，只影响 `single.json` 的站点和广告黑名单。
- **看状态**：本文件下方表格 + `output/status.json`。✅ 正常，🟡 这轮没抓到、用的缓存，❌ 彻底挂了。
- **为什么要缓存**：上游经常间歇性 502 / 超时，没缓存的话多仓列表会在 30 条和 80 条之间来回跳。脚本把每个源上次成功的条目记在 `output/cache.json`，这轮没抓到就沿用，列表只多不乱。
- **全红了**：上游集体跑路或你本地网络问题，换源即可；`multi.json` 不会被清空。
- **GitHub 60 天无活动会暂停定时任务**：本仓库每次提交都算活跃，一般不会触发；真停了去 Actions 点一次 `Run workflow`。

---

## 六、本地跑（可选）

装了 Python 3.8+ 的话（Windows 安装时勾选 Add to PATH）：

```bash
python scripts/update.py
```

跑完直接看 `output/` 目录。

---

## 七、常见问题

- **多仓里某个仓提示加载失败？** 那是上游本身挂了，换一个仓即可，下次更新会重新试探。
- **单仓聚合站点很多，但有一部分点开没内容？** 正常。聚合是把所有源的 `sites` 拼在一起，个别站点依赖作者自己的私有服务或已停更。
- **改了配置，App 里没变化？** 走加速前缀的会有缓存，等 5~30 分钟；或换个前缀。
- **能不能私有仓库？** 可以，但 raw 地址需要 `?token=`，很多 App 不支持，不建议。

---

## 源状态

<!-- STATUS_START -->
> 最近更新：2026-12-26 08:42:12（北京时间） · 成功 **8/10** · 多仓 **76** 条 · 单仓 **400** 站

| 源 | 状态 | 类型 | 地址 / 错误 |
| --- | --- | --- | --- |
| 4K小盒子 | ✅ | 单仓 | `http://xhztv.top/4k.json` |
| 小盒子 | ✅ | 单仓 | `http://xhztv.top/xhz` |
| 王二小 | ✅ | 单仓 | `https://d.kstore.dev/download/9280/wex.json` |
| 老刘备 | ✅ | 单仓 | `https://raw.liucn.cc/box/m.json` |
| 小马 | ✅ | 单仓 | `https://szyyds.cn/tv/x.json` |
| 肥猫 | 🟡 缓存 | - | `Expecting value: line 1 column 1 (char 0) [http://肥猫.com]` |
| 俊佬 | 🟡 缓存 | - | `<urlopen error [Errno 113] No route to host> [http://home.jundie.top:81/top98.js` |
| 高天流云 | ✅ | 单仓 | `https://gh-proxy.com/https://raw.githubusercontent.com/gaotianliuyun/gao/master/` |
| 拾光多仓 | ✅ | 多仓 | `http://xmbjm.fh4u.org/dc.txt` |
| 挺好多仓 | ✅ | 多仓 | `http://ztha.top/TVBox/GYCK.json` |
<!-- STATUS_END -->

---

## 免责声明

本项目仅用于个人学习与技术研究。所有配置均来自互联网公开分享，版权归原作者所有，请勿传播、售卖或用于商业用途；如涉及侵权，请联系删除。
