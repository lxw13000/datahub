package com.tsd.sano.es.controller.dto;

import lombok.Data;

/**
 * MONTH/YEAR人工历史导入请求参数。
 *
 * @author lxw
 */
@Data
public class ImportHistoryDateRangeDTO {

    /**
     * 已启用的MySQL源表名。
     */
    private String tableName;

    /**
     * 开始业务日期，格式yyyyMMdd，包含当天。
     */
    private String startDate;

    /**
     * 结束业务日期，格式yyyyMMdd，包含当天。
     */
    private String endDate;
}
