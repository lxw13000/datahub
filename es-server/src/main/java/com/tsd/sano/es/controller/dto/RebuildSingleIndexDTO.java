package com.tsd.sano.es.controller.dto;

import lombok.Data;

/**
 * SINGLE索引人工全量删除重建请求参数。
 *
 * @author lxw
 */
@Data
public class RebuildSingleIndexDTO {

    /**
     * 已启用且索引模式为SINGLE的MySQL源表名。
     */
    private String tableName;
}
