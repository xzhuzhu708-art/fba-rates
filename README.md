# fba-rates · 费率自动同步

配套「FBA 仓储费与库存健康工作台」的费率产出仓库。

工作台本身不联网抓费率，它只做一件事：**拉一份 `rates.json`，把有差异的行列出来，你点一下应用**。
这个仓库负责产出那份 `rates.json` —— 定时跑、比对、护栏拦截、出报告、可选推飞书。

## 一、它是怎么转起来的

```
GitHub Actions（每周一 10:00 北京时间）
        │  跑 sync_rates.py
        ▼
base.json（你认可的费率）──合并──> 外部来源（JSON feed / 公开费率页）
        │                              │
        └── 护栏：单条变动 > 30% 就拦下，不写进生效文件
        ▼
out/rates.json / out/rates_clothing.json / out/rates_toy.json
        │
        ▼
工作台「费率库 → 自动同步」填 raw URL，拉取 → 差异表 → 一键应用
```

## 二、工作台要填的地址

```
https://raw.githubusercontent.com/xzhuzhu708-art/fba-rates/main/rates-sync/out/rates.json
```

`raw.githubusercontent.com` 带 `Access-Control-Allow-Origin: *`，浏览器能直接跨域拉，不需要后端。
**注意：这个仓库必须保持 public**，私有仓库的 raw 链接浏览器不带 token 拉不到。

## 三、三种来源，按可靠性排

| 来源 | 怎么配 | 可靠性 |
|---|---|---|
| 人工核对 `overrides.json` | 你对照 Seller Central 改数字 | 最高，护栏不拦 |
| 外部 JSON feed（`config.json` 的 `json_feeds`） | 填任何返回费率 JSON 的地址 | 高，格式不对会跳过 |
| 公开费率页 HTML（`config.json` 的 `pages`） | 填帮助页/转载页地址 | 低，页面多为前端渲染，抽不到就跳过 |

**说人话**：亚马逊的费率页基本是 JS 渲染，纯正则抓不稳。所以这套设计的真实分工是——
脚本负责「每周提醒你该核对一次 + 把能自动抓的抓回来 + 拦截离谱变动」，你负责每周点一下确认。

## 四、命令

```bash
python3 rates-sync/sync_rates.py             # 正常同步，写 out/
python3 rates-sync/sync_rates.py --dry       # 只看差异，不写文件
python3 rates-sync/sync_rates.py --strict    # 有可疑变动 → 退出码 2（CI 里当红灯）
```

零第三方依赖，Python 3.9+，Windows / macOS / Linux 都能直接跑。

## 五、文件说明

- `base.json`：两套口径的当前费率（服装 clothing / 玩具 toy），是合并的基线
- `config.json`：来源配置、默认口径
- `overrides.json`：人工核对覆盖，优先级最高
- `sync_rates.py`：主脚本
- `out/rates.json`：扁平版（按 `default_caliber`），工作台直接拉这个
- `out/rates_toy.json` / `out/rates_clothing.json`：分口径版本
- `out/diff_report.md`：每次跑了什么、抽到几条、哪些被护栏拦了

## 六、数据格式（和工作台的契约）

```json
{
  "version": "auto-20261214",
  "effectiveFrom": "2026-09-01",
  "source": "…",
  "caliber": "toy",
  "sites": [{"site":"美国-标准件","normal":0.78,"peak":2.40,"unit":"cuft","fx":7.2}],
  "aged":  [{"site":"美国-标准件","unit":"cuft",
            "tiers":[0.5,1.0,1.5,5.45,5.70,5.90,6.90,7.90],
            "perItem":[0,0,0,0,0,0,0.30,0.35]}]
}
```

`tiers` 顺序固定：181-210 / 211-240 / 241-270 / 271-300 / 301-330 / 331-365 / 366-455 / 456+ 天。

## 七、飞书通知（可选）

仓库 Settings → Secrets and variables → Actions → New repository secret，加 `FEISHU_WEBHOOK`，
值是飞书自定义机器人地址（`https://open.feishu.cn/open-apis/bot/v2/hook/xxxx`）。
加了之后每次同步会把「可疑几条 + 前 10 条明细」推到群里；不加也不影响产出。
