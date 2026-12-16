# Elasticsearch 测试与正式环境强密码修改操作手册

按当前部署方式操作：没有 .env 文件，应用连接密码直接配置在 Compose 文件中，使用服务器上已可用的 docker-compose 命令。

执行顺序：

1. 将 xpack.security.enabled 设置为 true。
2. 重启现有 ES 容器，等待启动完成。
3. 进入 ES 容器，执行密码重置命令，成功后退出容器。
4. 更新其他应用的 ES 连接密码。
5. 重新创建使用环境变量传入密码的应用容器。
6. 验证 ES 认证、应用查询和同步正常。

ES 密码修改使用现有容器和原有数据挂载。先完成测试环境验证，再处理正式环境，尽量安排在同步空闲时段。

服务器目录及文件对应关系如下。

| 环境 | 服务器 ES 部署目录 | ES Compose 文件 | ES 容器 | 宿主机 HTTP 端口 |
|---|---|---|---|---|
| 测试 | datahub-test/elasticsearch8 | docker-compose-elasticsearch.yml | elasticsearch8-test | 9211 |
| 正式 | datahub/elasticsearch8 | docker-compose-elasticsearch.yml | elasticsearch8 | 9201 |

| 环境 | 新密码 |
|---|---|
| 测试 | BIbJuvzYxagOnhRE5dhJXarNbQ8OoIl! |
| 正式 | CcHFV4Hq1vvx6Z01u8WH6wwA9qCCc63! |

## 一、测试环境

### 1. 开启认证

在服务器 datahub-test/elasticsearch8 部署目录，修改 config/elasticsearch.yml：

~~~yaml
xpack.security.enabled: true
~~~

后续保持 true。保留其他原有配置。

### 2. 重启现有 ES 容器，等待启动完成

在宿主机执行：

~~~bash
docker restart elasticsearch8-test
~~~

查看启动日志：

~~~bash
docker logs --tail 100 -f elasticsearch8-test
~~~

等待 ES 节点启动完成，确认没有启动异常。观察完成后按 Ctrl+C 结束日志跟随。

如果认证原本已经开启，直接从第 3 步开始。

### 3. 进入容器，修改 ES 实际密码，然后退出

在宿主机进入现有 ES 容器：

~~~bash
docker exec -it elasticsearch8-test bash
~~~

进入容器后执行：

~~~bash
/usr/share/elasticsearch/bin/elasticsearch-reset-password -u elastic -i --url http://127.0.0.1:9200
~~~

按提示输入并再次确认测试新密码：

~~~text
BIbJuvzYxagOnhRE5dhJXarNbQ8OoIl!
~~~

直接输入密码本身，末尾包含感叹号。等待工具提示密码修改成功后，退出容器：

~~~bash
exit
~~~

密码修改立即生效。

### 4. 更新其他应用的 ES 连接密码

进入服务器 datahub-test/es-server 部署目录，修改 docker-compose-test.yml。

在 es-server 和 es-server-query 两个服务的 environment 中设置：

~~~yaml
ES_USERNAME: elastic
ES_PASSWORD: 'BIbJuvzYxagOnhRE5dhJXarNbQ8OoIl!'
~~~

其他直接连接测试 ES 的应用和查询工具，也更新为同一个新密码。

同时，将 datahub-test/elasticsearch8/docker-compose-elasticsearch.yml 中 environment 下的 ELASTIC_PASSWORD 同步为本次密码，保持部署配置一致：

~~~yaml
ELASTIC_PASSWORD: 'BIbJuvzYxagOnhRE5dhJXarNbQ8OoIl!'
~~~

该配置项用于后续部署配置；已有 elastic 账号的实际密码由第 3 步修改。

### 5. 重新创建使用环境变量传入密码的应用容器

在服务器 datahub-test/es-server 原部署目录执行：

~~~bash
docker-compose -f docker-compose-test.yml up -d --force-recreate es-server
~~~

这样应用会使用更新后的 ES_PASSWORD。单纯 docker restart 会继续使用容器创建时的旧环境变量。

### 6. 验证 ES 认证、应用查询和同步正常

以下命令在宿主机执行。

匿名访问应返回 401 Unauthorized：

~~~bash
curl -i http://127.0.0.1:9211/
~~~

使用新密码认证：

~~~bash
curl -u elastic http://127.0.0.1:9211/_security/_authenticate
~~~

按提示输入测试新密码，应返回 elastic 的用户信息。旧密码应认证失败。

ES 查询工具使用 Basic Auth：

~~~text
用户名：elastic
密码：BIbJuvzYxagOnhRE5dhJXarNbQ8OoIl!
~~~

确认原有索引和数据可以正常查询。

通过 Apifox 检查应用就绪：

~~~http
GET http://es-server-test.fofunlive.net/ready
~~~

请求头携带应用原有的有效 token。检查：

- 应用就绪。
- 业务查询正常。
- 同步正常。
- 日志中没有 ES 认证失败的 401。

测试环境的上述六步全部验证通过后，再执行正式环境步骤。

## 二、正式环境

### 1. 开启认证

在服务器 datahub/elasticsearch8 部署目录，修改 config/elasticsearch.yml：

~~~yaml
xpack.security.enabled: true
~~~

后续保持 true。保留其他原有配置。

### 2. 重启现有 ES 容器，等待启动完成

在宿主机执行：

~~~bash
docker restart elasticsearch8
~~~

查看启动日志：

~~~bash
docker logs --tail 100 -f elasticsearch8
~~~

等待 ES 节点启动完成，确认没有启动异常。观察完成后按 Ctrl+C 结束日志跟随。

如果认证原本已经开启，直接从第 3 步开始。

### 3. 进入容器，修改 ES 实际密码，然后退出

在宿主机进入现有 ES 容器：

~~~bash
docker exec -it elasticsearch8 bash
~~~

进入容器后执行：

~~~bash
/usr/share/elasticsearch/bin/elasticsearch-reset-password -u elastic -i --url http://127.0.0.1:9200
~~~

按提示输入并再次确认正式新密码：

~~~text
CcHFV4Hq1vvx6Z01u8WH6wwA9qCCc63!
~~~

直接输入密码本身，末尾包含感叹号。等待工具提示密码修改成功后，退出容器：

~~~bash
exit
~~~

密码修改立即生效。

### 4. 更新其他应用的 ES 连接密码

进入服务器 datahub/es-server 部署目录，修改 docker-compose.yml。

在 es-server 和 es-server-query 两个服务的 environment 中设置：

~~~yaml
ES_USERNAME: elastic
ES_PASSWORD: 'CcHFV4Hq1vvx6Z01u8WH6wwA9qCCc63!'
~~~

其他直接连接正式 ES 的应用和查询工具，也更新为同一个新密码。

同时，将 datahub/elasticsearch8/docker-compose-elasticsearch.yml 中 environment 下的 ELASTIC_PASSWORD 同步为本次密码，保持部署配置一致：

~~~yaml
ELASTIC_PASSWORD: 'CcHFV4Hq1vvx6Z01u8WH6wwA9qCCc63!'
~~~

该配置项用于后续部署配置；已有 elastic 账号的实际密码由第 3 步修改。

### 5. 重新创建使用环境变量传入密码的应用容器

在服务器 datahub/es-server 原部署目录执行：

~~~bash
docker-compose -f docker-compose.yml up -d --force-recreate es-server
~~~

这样应用会使用更新后的 ES_PASSWORD。单纯 docker restart 会继续使用容器创建时的旧环境变量。

### 6. 验证 ES 认证、应用查询和同步正常

以下命令在宿主机执行。

匿名访问应返回 401 Unauthorized：

~~~bash
curl -i http://127.0.0.1:9201/
~~~

使用新密码认证：

~~~bash
curl -u elastic http://127.0.0.1:9201/_security/_authenticate
~~~

按提示输入正式新密码，应返回 elastic 的用户信息。旧密码应认证失败。

ES 查询工具使用 Basic Auth：

~~~text
用户名：elastic
密码：CcHFV4Hq1vvx6Z01u8WH6wwA9qCCc63!
~~~

确认原有索引和数据可以正常查询。

通过 Apifox 检查应用就绪：

~~~http
GET http://es-server.fofunlive.net/ready
~~~

请求头携带应用原有的有效 token。检查：

- 应用就绪。
- 业务查询正常。
- 同步正常。
- 日志中没有 ES 认证失败的 401。

## 三、以后再次修改密码

认证已经开启时，保持 xpack.security.enabled 为 true，直接从对应环境的第 3 步开始。

顺序为：进入现有 ES 容器修改实际密码，退出容器，更新应用和部署配置中的密码，重新创建应用容器，验证连接及同步。

密码重置立即生效。单纯修改账号密码无需重启 ES。
