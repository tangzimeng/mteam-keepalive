# mteam-keepalive

多站点自动登录保活控制台（Docker 镜像，经 GHCR 分发）。

- 镜像：`ghcr.io/tangzimeng/mteam-keepalive:latest`
- 端口：8765
- 架构：linux/amd64

功能：Web 管理界面、多站点、多时间点定时、立即执行、验证码网页输入、登录态持久化。

凭据与登录态保存在挂载卷内，镜像本身不含任何账号信息。
