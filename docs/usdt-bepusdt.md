# USDT 收款（自建 BEpusdt）上线说明

> 新增一个付款方式「💲 USDT」，作为 `pay` 下的子开关接入现有订单流程（下单限流、到账锁单幂等、开通、群提示、
> 收款信息失效、对账、补偿重试、管理员关单 / 补单全部复用）。易支付通道不变。**默认关闭**。

## 1. 架构

```
用户 ──Telegram──> Bot(embyboss)
                     │ 下单 / 查单（内网 http://bepusdt:8080，签名）
                     ▼
                  BEpusdt（v1.24.4，只在 docker 网络内可达，宿主机只绑 127.0.0.1:18080 给 SSH 隧道进后台）
                     │ 扫块：TRON / BSC / Polygon / Solana 公共节点
                     │ 回调（内网 http://embyboss:8838/pay/usdt/notify，MD5 签名）
                     ▼
                  Bot：验签 → 核对订单号 / trade_id / 金额 / USDT 数额 / 地址 → 向 BEpusdt 查单二次确认 → 开通
```

- 不跳转 BEpusdt 收银台：Bot 在 Telegram 里直接显示网络、收款地址、精确数额（等宽字体点一下复制，另有复制按钮）、
  地址二维码、剩余时间。BEpusdt 不需要对公网开放。
- 商品仍按人民币定价，下单时 BEpusdt 按最新汇率（CoinGecko）换算：`应付 USDT = 人民币 ÷ (汇率 × 系数)`。
  面板里选「用户多付 x% / 少付 x%」，Bot 换算成 BEpusdt 的 `rate=~系数`（多付 2% → `~0.9804`）。
  用户侧文案只写「按下单时的汇率换算成 USDT」，不显示多付 / 少付比例（比例只在管理面板里看得到）。
- 只对价格 ≥ 最低金额（默认 50 元）的商品显示 USDT。
- 订单有效期默认 30 分钟（3~60），同样的秒数传给 BEpusdt，两边一起过期。**BEpusdt 过期后不再匹配转账**，
  超时才转的钱不会自动到账，需要管理员按交易哈希核对后「手动补单」。
- 同一地址同时有多笔同额订单时，BEpusdt 会把后一笔的数额加 0.01 区分，所以一定要按 Bot 显示的数额一分不差地转。
- 传给 BEpusdt 的商品名同样是不透明编号 `DJ…`；群提示与兑换码 / 易支付付费开通完全一样，不出现「购买」「USDT」。

## 2. 部署（主力服务器 /root/Sakura_embyboss_yqb）

`docker-compose.yml` 增加（与 mysql、embyboss 在同一个 compose 网络里）：

```yaml
  bepusdt:
    # v1.24.4（Docker Hub 上的标签是提交号 8a91be6），按 digest 固定，不用 latest
    image: v03413/bepusdt@sha256:53c17c0cc9fddc87dab86f9e8438093f6bb91e603eb6efe9b9e5eb363f04ea6b
    container_name: bepusdt
    restart: always
    volumes:
      - ./bepusdt/data:/var/lib/bepusdt   # SQLite 数据库（钱包、订单、配置）
      - ./bepusdt/log:/var/log/bepusdt
    ports:
      - '127.0.0.1:18080:8080'   # 只给 SSH 隧道进后台用，不对公网开放
```

首次启动时 BEpusdt 只在容器日志里打印一次后台账号、密码、安全入口和 API 对接令牌。部署脚本把它们直接写进
`/root/Sakura_embyboss_yqb/bepusdt/secrets.json`（权限 600），**不要**在终端里 `docker logs bepusdt` 原样输出给别人看。

`config.json` 的 `pay` 段增加（Bot 启动后会自动写出默认值，令牌由部署脚本从 secrets.json 填入）：

```json
"usdt": {
    "status": false,
    "api_url": "http://bepusdt:8080",
    "api_token": "<BEpusdt 对接令牌>",
    "notify_url": "http://embyboss:8838/pay/usdt/notify",
    "chain_choices": ["usdt.trc20", "usdt.bep20", "usdt.polygon", "usdt.solana"],
    "trade_types": ["usdt.trc20", "usdt.bep20", "usdt.polygon", "usdt.solana"],
    "markup_percent": 2,
    "min_amount": 50,
    "expire_minutes": 30
}
```

- `chain_choices`：面板里能开关的网络；`trade_types`：当前启用的网络。以后加链（如 `usdc.trc20`）：先在 BEpusdt
  后台给这条链加收款地址，再把交易类型写进这两个列表、重启 Bot。可选值见 `bot/schemas/usdt_chains.py`。
- 数据库迁移 `20261217_09` 只给 `pay_order` 加 4 列（pay_channel / crypto_amount / crypto_address / crypto_tx_hash）和一个索引。

## 3. 进 BEpusdt 后台（SSH 隧道）

```bash
ssh -p 48271 -L 18080:127.0.0.1:18080 root@38.46.221.197
# 浏览器打开 http://127.0.0.1:18080<安全入口>，用 secrets.json 里的账号密码登录
# 查看安全入口 / 账号：在服务器上 cat /root/Sakura_embyboss_yqb/bepusdt/secrets.json（只给主人看）
```

### 3.1 主人填 TronGrid API Key（二选一）

BEpusdt 官方强烈建议配置（免费，https://www.trongrid.io/register → API Keys → Create API Key）。

**方式 A：后台填写（推荐）**
1. 按上面的方法建 SSH 隧道、登录后台。
2. 「系统管理」→「区块节点」→「Tron 网络」，把 Key 填进「TronGrid Api Key」，保存，立即生效。

**方式 B：服务器上用脚本写入（不经浏览器）**
```bash
cd /root/Sakura_embyboss_yqb/bepusdt
read -rs TRONGRID_KEY && export TRONGRID_KEY       # 粘贴 Key 后回车，屏幕上不显示
# bep_admin.py 来自仓库 scripts/bep_admin.py，部署时已放在 bepusdt 目录
docker run --rm --network sakura_embyboss_yqb_default -e TRONGRID_KEY \
  -v $PWD/secrets.json:/s.json:ro -v $PWD/bep_admin.py:/a.py:ro --entrypoint python \
  ghcr.io/mistquay/sakura_embyboss:latest /a.py /s.json http://bepusdt:8080 \
  set-conf rpc_endpoint_tron_grid_api_key env:TRONGRID_KEY
unset TRONGRID_KEY
```

### 3.2 主人填 BSC / Polygon 的 Alchemy RPC（BEP20 必需）

BEpusdt 内置的 BSC、Polygon 公共节点（nodies.app）现在要求付费订阅，免 Key 的公共 BSC 节点都限流或禁用 eth_getLogs，
扫不了块。上线时：**BEP20 在面板里先关**；Polygon 先用免 Key 的 `https://polygon.drpc.org` 过渡（偶尔限流）。

1. 注册 https://www.alchemy.com/ （免费额度每月 3 亿 CU，够两条链扫块），建一个 App，在 Networks 里勾选
   **BNB Smart Chain Mainnet** 和 **Polygon PoS Mainnet**，复制 API Key。
2. RPC 地址（以 Alchemy 控制台里显示的 Endpoint 为准，直接复制；下面是常见格式）：
   - BSC：`https://bnb-mainnet.g.alchemy.com/v2/<Key>`
   - Polygon：`https://polygon-mainnet.g.alchemy.com/v2/<Key>`
3. 填写（二选一）：
   - 后台：SSH 隧道登录后「系统管理」→「区块节点」→ BSC / Polygon，分别填上面两个地址，保存。
   - 服务器脚本（屏幕不显示 Key）：
     ```bash
     cd /root/Sakura_embyboss_yqb/bepusdt
     read -rs ALCHEMY_KEY
     export BSC_RPC="https://bnb-mainnet.g.alchemy.com/v2/$ALCHEMY_KEY" POLYGON_RPC="https://polygon-mainnet.g.alchemy.com/v2/$ALCHEMY_KEY"
     A="docker run --rm --network sakura_embyboss_yqb_default -e BSC_RPC -e POLYGON_RPC -v $PWD/secrets.json:/s.json:ro -v $PWD/bep_admin.py:/a.py:ro --entrypoint python ghcr.io/mistquay/sakura_embyboss:latest /a.py /s.json http://bepusdt:8080"
     $A set-conf rpc_endpoint_bsc env:BSC_RPC
     $A set-conf rpc_endpoint_polygon env:POLYGON_RPC
     unset ALCHEMY_KEY BSC_RPC POLYGON_RPC
     ```
4. 填好后告诉管理员：在 Bot 面板「💲 USDT 收款」里把 USDT · BEP20 打开，按第 5 节各测一笔。

### 3.3 收款地址

后台「钱包管理」→ 添加，或用同一个脚本：
```bash
A="docker run --rm --network sakura_embyboss_yqb_default -v $PWD/secrets.json:/s.json:ro -v $PWD/bep_admin.py:/a.py:ro --entrypoint python ghcr.io/mistquay/sakura_embyboss:latest /a.py /s.json http://bepusdt:8080"
$A add-wallet usdt.trc20   <T 开头地址>
$A add-wallet usdt.bep20   <0x 地址>
$A add-wallet usdt.polygon <同一个 0x 地址>
$A add-wallet usdt.solana  <Solana 钱包主地址>
$A wallets
```
地址必须是主人自己钱包的地址。Solana 填钱包主地址（BEpusdt 按代币账户的 owner 匹配），不要填 USDT 代币账户地址。

## 4. 管理面板

/config →「💳 支付设置」→「💲 USDT 收款」（仅 owner）：开关、启用网络、价格换算（用户多付 / 少付 x%）、最低金额、
订单有效分钟、「🔌 测试连接」（BEpusdt 是否可达、对接令牌是否正确）、「🧾 USDT 订单」。

订单详情、USDT 订单列表、查人页（/xsfind，可直接输入交易哈希或收款地址）都会显示网络、实收 USDT、收款地址、交易哈希
（带区块浏览器链接）。

## 5. 真实小额转账测试（打开开关前，主人从钱包转账）

准备：在商品管理里临时建一个**价格不低于最低金额**的测试商品（或临时把最低金额调成 0 元、商品价格调低），
测试账号用主人自己的 TG。每条链各一笔：

1. 面板里打开 USDT 开关（只开要测的那条网络也行）。
2. 测试账号私聊 Bot →「💳 购买」→ 测试商品 →「💲 USDT」→ 选网络（TRC20 / BEP20 / Polygon / Solana）。
3. 核对 Bot 发来的收款信息：网络、地址（应是主人的地址）、数额、剩余时间。
4. 从钱包**用同一网络**向该地址转 **正好** 显示的数额（交易所提币注意手续费另算，保证到账数额一分不差）。
5. 预期：链上确认后 1~3 分钟内私聊收到「💰 已收到付款…实收：x USDT（TRC20）」→ 开通结果 → 群里出现与兑换码一样的提示；
   订单详情里有交易哈希，点浏览器链接能看到这笔转账。
6. 四条链都通过后，按需要恢复最低金额 / 删除测试商品，正式打开 USDT。

若某条链迟迟不到账：订单详情点「🔄 向 BEpusdt 查单」；看 BEpusdt 扫块日志 `tail -n 200 /root/Sakura_embyboss_yqb/bepusdt/log/task.log`（不要用 `docker logs bepusdt`，避免把首次启动信息带出来）里该网络有无报错
（公共节点限流时 TRON 建议填 TronGrid Key，EVM / Solana 可在后台「区块节点」换自有 RPC）。

## 6. 回滚

1. 面板关掉 USDT（或 config.json 里 `pay.usdt.status=false`）——立即停用，不影响易支付。
2. 回滚 Bot 镜像：
   ```bash
   cd /root/Sakura_embyboss_yqb
   docker exec mysql sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" embyboss -e "UPDATE alembic_version SET version_num=\"20261215_08\";"'
   docker tag ghcr.io/mistquay/sakura_embyboss:rollback-<日期>-pre-usdt ghcr.io/mistquay/sakura_embyboss:latest
   docker compose up -d --no-deps embyboss
   ```
   旧代码不认识新迁移号，必须先把 alembic_version 改回 08；新加的 4 列旧代码不读，留着无害。`config.json` 里的
   `pay.usdt` 段旧代码会忽略，但旧代码一旦保存配置（改任何面板设置）就会把这段删掉；BEpusdt 对接令牌另存在
   `bepusdt/secrets.json`，再升级时从那里补回即可。部署前的 config.json 和数据库备份在 `backup-20261217-usdt/`。
3. 不再需要 BEpusdt 时：`docker compose stop bepusdt`（数据在 ./bepusdt/data，可留存）。
