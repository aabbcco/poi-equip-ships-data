# poi-equip-ships-data

舰队 Collection 装备→舰娘映射数据服务，通过 GitHub Pages 提供 REST API。

## API 端点

| 端点 | 说明 |
|------|------|
| `https://aabbcco.github.io/poi-equip-ships-data/index.json` | 元数据（更新时间、条目数） |
| `https://aabbcco.github.io/poi-equip-ships-data/initial_equip_ships.json` | 装备→舰娘映射 |
| `https://aabbcco.github.io/poi-equip-ships-data/kaisou_materials.json` | 舰船改造消耗（弹钢/道具/装备） |

### index.json

```json
{
  "updated_at": "2026-05-12T04:00:00Z",
  "equip_count": 233,
  "ship_entry_count": 1273
}
```

### initial_equip_ships.json

```json
{
  "1": [{ "name": "占守", "level": 1 }, { "name": "国後", "level": 1 }],
  "3": [{ "name": "朝潮改", "level": 20 }]
}
```

## 部署步骤

### 1. 创建 GitHub 仓库

在 GitHub 上创建仓库 `yuki/poi-equip-ships-data`（Public）。

### 2. 推送代码

```bash
cd poi-equip-ships-data
git remote add origin git@github.com:yuki/poi-equip-ships-data.git
git add -A
git commit -m "init: equipment-ships data service"
git push -u origin main
```

### 3. 启用 GitHub Pages

Settings → Pages：

- **Source**: Deploy from a branch
- **Branch**: `gh-pages` / `/ (root)`
- Save

> `gh-pages` 分支将在首次 CI 运行时自动创建，无需手动创建。

### 4. 首次触发数据同步

Actions → Sync Equipment Data → **Run workflow** → Run workflow

首次运行会：
1. Clone `yukikuri/akashi-list`
2. 运行 `scripts/extract.js` 提取装备→舰娘数据
3. 生成 `index.json` 元数据
4. 通过 `peaceiris/actions-gh-pages` 推送到 `gh-pages` 分支

### 5. 验证

```bash
curl https://yuki.github.io/poi-equip-ships-data/index.json
curl https://yuki.github.io/poi-equip-ships-data/initial_equip_ships.json
```

> Pages 首次部署后可能需要 1-2 分钟生效。

### 6. 插件连接

在 `poi-plugin-leveling-plan` 的 `services/equip-sync-service.es` 中，确认 `PAGES_BASE` 常量指向正确地址：

```js
const PAGES_BASE = 'https://yuki.github.io/poi-equip-ships-data'
```

## 更新机制

| 触发方式 | 说明 |
|---------|------|
| **定时** | 每日 UTC 4:00 自动执行 |
| **手动** | Actions → Sync Equipment Data → Run workflow |

每次更新会重新 clone akashi-list、提取数据、生成 JSON，如有变化则推送到 `gh-pages`。

### 改造消耗数据来源（kaisou_materials.json）

- **api_start2**：`https://raw.githubusercontent.com/Tibowl/api_start2/master/start2.json` — 改造链、等级、弹钢消耗及 `api_mst_shipupgrade` 基础字段（相比 `api.kcwiki.moe/start2` 维护当天即同步）。
- **官方游戏客户端 `main.js`**：`https://w01y.kancolle-server.com/kcs2/js/main.js` — 通过 `scripts/get_kaisou_materials.js` 动态反混淆字符串表并在 Node `vm` 沙箱中直接执行 `ShipUpgradeModel`、`ShipUpgradeModelHolder`、`KaizoValidateModel` 映射表及 `convertSlotItem` 装备映射表（不依赖混淆变量名与偏移常量）。覆盖全部消耗品（开发资材/高速建造材/新型砲熕资材/工厂资源/改修资材等）及装备类改造要求（含★条件，如熟练瞭望员★max、电探★+4、新型高温高圧缶等）。

脚本内置抽样断言（由良改二偵、川内改二偵、高波改二偵、青葉改偵、大和改二、白雪改二、以及 2026-12-18 新增的五月雨改補/時津風改二/嵐改襲/萩風改偵/伊58改哨等），并拦截未知消耗字段与虚拟装备 ID 泄漏，数据退化时 CI 会直接失败。

### 过渡期兼容（legacy 899 双发）

旧版插件（≤0.4.0）读不懂 `equipment` 字段，会丢锅炉需求。因此本仓库在过渡期对锅炉边
**双发**：`equipment [[87,n]]` 与 `consumable [[899,n]]` 并存——旧插件继续显示「缶」，
新插件把 899 转换回装备 87 并在有真实 equipment 行时忽略镜像，两侧都不会重复计数。
同时 `index.json` 写入 `kaisou_schema: 2`，供新插件门禁判断远端数据格式
（低于 2 时插件回退内置 bundle）。待新版插件采用率足够后，双发与 `899` 一并退役。

`force_orphan: true` 保证 `gh-pages` 分支永远只有 1 个 commit，不堆积历史。

## 文件结构

```
main 分支 (开发维护)
├── scripts/extract.js              # 从 akashi-list HTML 提取装备→舰娘数据
├── scripts/get_kaisou_materials.js # 从 Tibowl/api_start2 + 官方 main.js 生成改造消耗
└── .github/workflows/sync.yml      # CI: cron + dispatch

gh-pages 分支 (CI 自动生成，对外 API)
├── index.json
└── initial_equip_ships.json
```
