# 连接配置与镜像构建

## 正式与测试

`.env.prod`从原`application-prod.yml`迁移，`.env.test`从原`application-test.yml`迁移，均不提交Git。
将对应env文件与Compose文件放到服务器的`es-server`目录。

正式环境：

```bash
docker-compose -f docker-compose.yml up -d --force-recreate --no-build es-server
```

测试环境：

```bash
docker-compose -f docker-compose-test.yml up -d --force-recreate --no-build es-server
```

正式Compose自动读取同目录`.env.prod`，测试Compose自动读取`.env.test`，命令无需增加`--env-file`。
原有`-p`项目名、镜像版本环境变量及`query-handoff`参数继续使用。
查询接管实例读取相同连接配置，继续固定为`query`模式并关闭同步。

`ES_HOST_URIS`保留原YAML的宿主机地址供参考，`ES_URIS`保持原Compose的容器网络地址。
连接信息以env文件为准，不需要在`environment`中逐项重复；`environment`仅保留端口、运行模式和Java参数等实例配置。
宿主机直接运行prod/test时，将`ES_URIS`设为对应`ES_HOST_URIS`的值。
正式和测试的地址、密码不得混用。

修改env后需要重新创建对应应用容器，单独`restart`不会更新容器环境变量。
这里配置的是应用连接信息，不会修改MySQL、ES或Redis服务端账号。

`deploy-es-server.sh`默认读取同目录`.env.prod`，`deploy-es-server-test.sh`默认读取`.env.test`。
两种Compose和部署脚本均可用`ENV_FILE`覆盖文件路径；相对路径以Compose/脚本所在目录为准。
部署调用Token默认取`SANO_API_TOKENS`中的首个值，也保留`SYNC_API_TOKEN`覆盖方式。
原有drain、接管与回滚流程不变。

## 本地调试

IDE仍使用`dev`连接测试、`develop`连接正式；本地YAML保留原连接默认值和调试开关。
无需在IDE中加载Docker的env文件。原有环境变量覆盖方式继续生效。

## 镜像构建

继续使用`docker-build.sh`或`docker-build.bat`，脚本已自动启用`docker`构建配置。
手动构建：

```bash
mvn -Pdocker -DskipTests clean package
docker build -t lxw13000/sano-es-server:版本号 .
```

Docker仅复制`target/es-server-docker.jar`；该产物不包含本地`dev/develop`配置。
正式、测试及示例配置仅包含环境变量引用，API Token不再硬编码进Java类。
普通IDE/Maven开发流程保持原样。切换构建配置时使用`clean`，避免旧资源残留。

`.env.example`只有字段说明；真实env文件同时被Git及Docker构建上下文忽略。
不要在分享的终端输出中运行不加筛选的`docker-compose config`，它会展开真实凭据。
