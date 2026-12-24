FROM ubuntu:latest
LABEL authors="ancha"

ENTRYPOINT ["top", "-b"]