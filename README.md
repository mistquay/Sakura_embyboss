# 🌸 Sakura_embyboss 初学练习版（重构中）

<p align="center">
<img src="image/bot2.png" alt="bot"><br>
<a href="https://github.com/berry8838/Sakura_embyboss/stargazers"><img src="https://img.shields.io/github/stars/berry8838/Sakura_embyboss" alt="stars"></a> 
<a href="https://github.com/berry8838/Sakura_embyboss/forks"><img src="https://img.shields.io/github/forks/berry8838/Sakura_embyboss" alt="forks"></a> 
<a href="https://github.com/berry8838/Sakura_embyboss/issues"><img src="https://img.shields.io/github/issues/berry8838/Sakura_embyboss" alt="issue"></a>  
<a href="https://github.com/berry8838/Sakura_embyboss/blob/master/LICENSE"><img src="https://img.shields.io/github/license/berry8838/Sakura_embyboss" alt="license"></a> 
<a href="https://hub.docker.com/r/jingwei520/sakura_embyboss" ><img src="https://img.shields.io/docker/v/jingwei520/sakura_embyboss/latest?logo=docker" alt="docker"></a>
<a href="https://hub.docker.com/r/jingwei520/sakura_embyboss/tags" ><img src="https://img.shields.io/badge/platform-amd64%20arm64-pink" alt="plat"></a>
<a href="https://github.com/berry8838/Sakura_embyboss/actions/workflows/publish-docker_on_master.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/berry8838/Sakura_embyboss/publish-docker_on_master.yml?branch=master" alt="Build status" />
</a>
</p>
<br>

## 📜 项目说明（重构中，暂停更新）

- **用Telegram管理Emby用户**（开服） 安装使用 👉 [项目文档](https://berry8838.github.io/Sakura_embyboss)
- **推荐使用 Debian 11操作系统，AMD处理器架构。目前ARM也支持（如有问题请反馈issue）**
- 解决不了大的技术问题（因为菜菜），如需要，请自行fork修改，~~如果能提点有意思的pr更好啦~~
- 反馈请尽量 issue，看到会处理

> **声明：本项目仅供学习交流使用，仅作为辅助工具借助tg平台方便用户管理自己的媒体库成员，对用户的其他行为及内容毫不知情**
<br>

## 管理员群内发言 / 频道发言

- **群内发言**：管理员私聊机器人发送 `/groupsay`，或在管理面板点击“📣 群内发言”，选择配置中的授权群（`group`）。
- **频道发言**：管理员私聊机器人发送 `/channelsay`，或在管理面板点击“📢 频道发言”，目标是配置里的关联频道（`chanel`）。`chanel` 请保持 `config_example.json` 里的写法，即不带 `@` 的频道用户名，因为“频道入口”按钮会拿它拼 `t.me/` 链接；频道发言本身也能识别 `@用户名`、`t.me/用户名` 或 `-100` 开头的数字 ID。

之后发送文字或单条图片、视频、文件等消息，机器人先在私聊中显示预览，再选择：

| 按钮 | 效果 |
| --- | --- |
| ✅ 确认发送 | 只发布，不置顶 |
| 📌 发送并置顶 | 发布后静默置顶（不给成员推送置顶通知） |
| 🔔 发送、置顶并通知 | 发布后置顶，并通知成员 |
| ❌ 取消 | 放弃这条草稿 |

置顶失败（机器人不是管理员或缺少权限）时消息照常发出，结果里会提示“⚠️ 置顶失败”及所需权限，可手动置顶或补权限后再发。

输入时可用 `/cancel` 取消；预览后的草稿有效期为 10 分钟，也可点击“取消”。输入和确认时都会检查当前管理员身份与授权群 / 频道配置。图片合集暂不支持。

机器人所需权限：

- 群：能发消息；要置顶需是群管理员并开启“置顶消息（Pin messages）”权限。
- 频道：需是频道管理员并开启“发布消息（Post messages）”；要置顶还需开启“编辑他人消息（Edit messages of others）”，Telegram 频道里置顶归这项权限管。

## 未托管 Emby 账号核对

管理员私聊机器人发送 `/unmanaged`，或在管理面板点击“🔍 未托管账号”。机器人实时读取主服 Emby 用户，按 Emby 用户 ID 与 `emby`（TG 绑定账号）、`emby2`（机器人创建但尚未绑定 TG 的账号）两张表对比，列出服务器上存在、机器人两张表均未登记的账号。

名单包含未托管的管理员和禁用账号，并标注状态；用户名相同但 ID 不同仍视为未托管，已有记录的白名单、过期或禁用账号不会因状态被误报。短名单直接显示用户名和 Emby ID，长名单发送 UTF-8 TXT 文件。仅管理员私聊可查看，读取失败时不生成名单。

此功能只查询，不删除、封禁或修改绑定；仅核对配置中的主服，不混入扩展服务器账号。不要用 `/syncunbound true` 代替查询，该旧命令涉及删除操作。

## 💐 Our Contributors

<a href="https://github.com/berry8838/Sakura_embyboss/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=berry8838/Sakura_embyboss" />
</a>  

## 特别感谢（排序不分先后）<img src="image/bixin.jpg" alt="比心" height=30>

- [Pyrofork • 持续维护的 Pyrogram 兼容 MTProto 框架](https://github.com/Mayuri-Chan/pyrofork)
- [Nezha探针 • 自托管、轻量级、服务器和网站监控运维工具](https://github.com/naiba/nezha)
- [小宝 • 按钮风格](https://t.me/EmbyClubBot)
- [MisakaF_Emby • 启发](https://github.com/MisakaFxxk/MisakaF_Emby)
  以及  [EMBY API官方文档](https://swagger.emby.media/?staticview=true#/UserService)
- [Nolovenodie • 播放榜单海报推送借鉴](https://github.com/Nolovenodie/EmbyTools)
- [罗宝 • 提供的代码援助](https://github.com/dddddluo)
- [折花 • 日榜周榜推送设计图](https://github.com/U41ovo)<br>


## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=berry8838/Sakura_embyboss&type=Date)](https://star-history.com/#berry8838/Sakura_embyboss)
