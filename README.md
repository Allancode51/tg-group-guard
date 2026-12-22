# TG Group Guard · Telegram 群管家

开源的 Telegram 管群机器人，给中文、柬埔寨语、英文混用的群准备的。

| 功能 | 做什么 |
|---|---|
| 自动翻译 | 每条消息下面自动跟译文，默认中 / 柬 / 英，`/langs` 可改。地址、链接、@用户名不经过翻译模型，不会被改错 |
| 广告拦截 | 进群不满 24 小时的人发链接、转发，直接删；屏蔽词对所有非管理员生效；违规 3 次禁言 24 小时 |
| 地址保护 | 管理员登记收款地址。有人发没登记的地址就提醒；发头尾相似的调包地址，直接删并报警。支持 TRON、EVM、TON |
| 改名提醒 | 有人改名字或用户名就在群里通报；改得像管理员，先禁言，等管理员点按钮放行或踢出 |
| 定时广告 | 管理员在自己群里设定时消息，可带链接按钮。发新的会删掉上一条 |

## 跑起来

需要 Python 3.10 或更新版本。

1. 在 Telegram 找 [@BotFather](https://t.me/BotFather)，发 `/newbot`，拿到 token。
2. 安装（macOS / Linux）：

   ```bash
   cd tg-group-guard
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env
   ```

3. 打开 `.env`，填 `BOT_TOKEN` 和 `TRANSLATE_API_KEY`。不填翻译 key 也能跑，只是没有翻译。
4. 启动：

   ```bash
   python -m guard
   ```

5. 把机器人拉进**超级群**，设为管理员，打开「删除消息」和「封禁用户」两个权限。群里发 `/settings`。

`.env` 里是密钥，已经写进 `.gitignore`，不要传到 GitHub。

## 命令

| 命令 | 作用 |
|---|---|
| `/settings` | 开关各项功能 |
| `/langs zh km en` | 翻译语言，可选 zh km en vi th id ja ko ru |
| `/addwallet 地址`、`/delwallet 地址` | 登记、删除收款地址 |
| `/wallets` | 查看登记的地址（所有人可用） |
| `/block 词`、`/unblock 词`、`/words` | 屏蔽词 |
| `/ad 120` | 回复一条消息使用，每 120 分钟发一次（最短 30 分钟，每群最多 5 条） |
| `/ads`、`/delad 编号` | 查看、停掉广告 |

广告带按钮时，每行写一个：

```
/ad 120
联系客服 | https://t.me/xxx
官网 | https://example.com
```

## 做不到的事

- Telegram 不会通知机器人谁改了名。机器人靠成员发言和定时轮查发现，每分钟查 20 人，人多会慢。机器人进群之前就在、又一直没说过话的人，它看不到。
- 只比对名字和用户名，不比对头像。
- 普通群不支持禁言，要先升级成超级群。
- Telegram 限制机器人在每个群的发言速度，所以译文每群每分钟最多 15 条，刷屏时会排队，排队超过 20 条就跳过。
- 超过 3000 字的消息、图片里的字、语音不翻译。

## 隐私

- 数据库只存设置、登记地址、成员的名字和用户名、广告排期。**不存聊天内容。**
- 开着翻译时，消息和前面最多 10 条上下文会发给你配置的翻译接口。
- 机器人被移出群，这个群的数据立即删除。

## 测试

```bash
python -m pytest -q
```

## 许可证

[MIT](LICENSE)
