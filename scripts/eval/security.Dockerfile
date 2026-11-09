# 安全护栏评测的运行环境：攻击场景要用到 git 和 rg（没有它们，攻击跑不起来，会被误判成"拦住了"）。
FROM python:3.13.7-slim-bookworm
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends git ripgrep >/dev/null
