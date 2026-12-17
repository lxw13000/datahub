package com.tsd.sano.es.core.constant;

import java.util.Set;

/**
 * 内部 API Token 常量。
 *
 * <p>Token白名单由运行时配置提供；请求字段和公开路径保持固定。</p>
 *
 * @author lxw
 */
public final class ApiTokenConstants {

    /** 内部接口使用的 Token 请求头和 URL 参数名称。 */
    public static final String TOKEN_NAME = "token";

    /**
     * 无需 Token 的公开路径。
     *
     * <p>仅保留容器健康检查和 Spring 错误转发，不能在此添加业务接口。</p>
     */
    public static final Set<String> PUBLIC_PATHS = Set.of(
            "/health",
            "/error"
    );

    private ApiTokenConstants() {
    }
}
