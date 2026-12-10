package com.tsd.sano.es.controller;

import com.tsd.sano.es.controller.dto.ImportHistoryDateRangeDTO;
import com.tsd.sano.es.controller.dto.RebuildSingleIndexDTO;
import com.tsd.sano.es.core.exception.ServiceException;
import com.tsd.sano.es.core.result.ResultVO;
import com.tsd.sano.es.modules.config.EsImportProperties;
import com.tsd.sano.es.modules.config.EsServiceModeManager;
import com.tsd.sano.es.modules.config.SyncTableConfig;
import com.tsd.sano.es.modules.config.IndexMode;
import com.tsd.sano.es.modules.index.EsIndexManager;
import com.tsd.sano.es.modules.index.EsIndexNameResolver;
import com.tsd.sano.es.modules.reconcile.service.ReconcileStatisticsService;
import com.tsd.sano.es.modules.tplusone.service.SanoImportTaskService;
import com.tsd.sano.es.modules.tplusone.task.TPlusOneImportTask;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.apache.commons.lang3.StringUtils;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.time.LocalDate;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;

/**
 * ES数据导入控制器
 *
 * @author lxw
 * @version V1.1
 * @date 2024-7-18
 */
@RestController
@RequestMapping("/import")
@RequiredArgsConstructor
@Slf4j
public class EsImportController {

    /**
     * 手动导入接口日期格式
     */
    private static final DateTimeFormatter IMPORT_DATE_FORMATTER = DateTimeFormatter.BASIC_ISO_DATE;


    /**
     * T+1持久任务服务
     */
    private final SanoImportTaskService importTaskService;

    /**
     * T+1任务编排入口
     */
    private final TPlusOneImportTask importTask;

    /**
     * T+1启用表配置
     */
    private final EsImportProperties importProperties;

    /**
     * 物理索引存在性检查组件
     */
    private final EsIndexManager indexManager;

    /**
     * 独立异步统计对账入口
     */
    private final ReconcileStatisticsService reconcileStatisticsService;

    /**
     * all/query实例角色门禁
     */
    private final EsServiceModeManager serviceModeManager;

    /**
     * 创建T+1任务索引；query模式或T+1总开关关闭时拒绝执行
     */
    @GetMapping("/createImportTaskIndex")
    public ResultVO<String> createImportTaskIndex() {
        importTask.requireEnabled();
        importTaskService.createIndex();

        return ResultVO.successMessage("创建导入任务索引");
    }

    /**
     * 手动补指定日期的数据，日期格式为yyyyMMdd
     */
    @GetMapping("/importAppointDay")
    public ResultVO<String> importAppointDay(String date) {
        if (StringUtils.isBlank(date)) {
            throw new ServiceException("导入日期不能为空，请使用yyyyMMdd，例如：20260701");
        }
        try {
            LocalDate importDate = LocalDate.parse(date, IMPORT_DATE_FORMATTER);
            boolean submitted = importTask.importDateRange(importDate, importDate);
            return ResultVO.resultMsg(submitted, "指定日期导入任务提交");
        } catch (DateTimeParseException e) {
            throw new ServiceException("导入日期格式错误，请使用yyyyMMdd，例如：20260701");
        }
    }

    /**
     * 手动补指定日期段的数据，日期格式为yyyyMMdd，起止日期均包含
     */
    @GetMapping("/importDateRange")
    public ResultVO<String> importDateRange(String startDate, String endDate) {
        if (StringUtils.isBlank(startDate) || StringUtils.isBlank(endDate)) {
            throw new ServiceException("导入日期段不能为空，请使用yyyyMMdd，例如：startDate=20260601&endDate=20260605");
        }
        try {
            LocalDate start = LocalDate.parse(startDate, IMPORT_DATE_FORMATTER);
            LocalDate end = LocalDate.parse(endDate, IMPORT_DATE_FORMATTER);
            if (start.isAfter(end)) {
                throw new ServiceException("开始日期不能大于结束日期");
            }
            if (end.isAfter(LocalDate.now())) {
                throw new ServiceException("结束日期不能是未来时间");
            }
            boolean submitted = importTask.importDateRange(start, end);
            return ResultVO.resultMsg(submitted, "指定日期段导入任务提交");
        } catch (DateTimeParseException e) {
            throw new ServiceException("导入日期格式错误，请使用yyyyMMdd，例如：startDate=20260601&endDate=20260605");
        }
    }

    /**
     * 手动补指定单表的完整日期段数据
     *
     * <p>调用方确认日期段未同步后，接口直接创建该表对应的PENDING任务并触发待任务队列扫描</p>
     */
    @GetMapping("/importTableDateRange")
    public ResultVO<String> importTableDateRange(String tableName, String startDate, String endDate) {
        if (StringUtils.isBlank(tableName)) {
            throw new ServiceException("导入表tableName不能为空，例如：sano_game_record");
        }
        if (StringUtils.isBlank(startDate) || StringUtils.isBlank(endDate)) {
            throw new ServiceException("导入日期段不能为空，请使用yyyyMMdd，例如：startDate=20260601&endDate=20260605");
        }

        try {
            LocalDate start = LocalDate.parse(startDate, IMPORT_DATE_FORMATTER);
            LocalDate end = LocalDate.parse(endDate, IMPORT_DATE_FORMATTER);
            if (start.isAfter(end)) {
                throw new ServiceException("开始日期不能大于结束日期");
            }
            if (end.isAfter(LocalDate.now())) {
                throw new ServiceException("结束日期不能是未来时间");
            }

            String result = importTask.importTableDateRange(tableName.trim(), start, end);
            return ResultVO.successMessage(result);
        } catch (DateTimeParseException e) {
            throw new ServiceException("导入日期格式错误，请使用yyyyMMdd，例如：startDate=20260601&endDate=20260605");
        }
    }

    /**
     * 人工初始化MONTH/YEAR历史数据，JSON请求体包含表名和日期段，起止日期均包含，格式yyyyMMdd。
     *
     * <p>后台逐日覆盖写入，不写入sano_import_task，不删除已有索引；忙碌时拒绝，
     * 中断后不自动续跑，需根据日志或通知人工重新提交。建议历史范围截止昨天。</p>
     */
    @PostMapping("/importHistoryDateRange")
    public ResultVO<String> importHistoryDateRange(@RequestBody ImportHistoryDateRangeDTO dto) {
        String tableName = dto.getTableName();
        String startDate = dto.getStartDate();
        String endDate = dto.getEndDate();
        if (StringUtils.isBlank(tableName)) {
            throw new ServiceException("导入表tableName不能为空");
        }
        if (StringUtils.isBlank(startDate) || StringUtils.isBlank(endDate)) {
            throw new ServiceException("导入日期段不能为空，请使用yyyyMMdd");
        }
        try {
            LocalDate start = LocalDate.parse(startDate, IMPORT_DATE_FORMATTER);
            LocalDate end = LocalDate.parse(endDate, IMPORT_DATE_FORMATTER);
            if (start.isAfter(end)) {
                throw new ServiceException("开始日期不能大于结束日期");
            }
            if (end.isAfter(LocalDate.now())) {
                throw new ServiceException("结束日期不能是未来时间");
            }
            return ResultVO.successMessage(importTask.importHistoryDateRange(tableName.trim(), start, end));
        } catch (DateTimeParseException error) {
            throw new ServiceException("导入日期格式错误，请使用yyyyMMdd，例如：20261015");
        }
    }

    /**
     * 人工提交SINGLE全量删除重建，JSON请求体包含表名；此操作会删除固定索引及全部数据，禁止用GET触发。
     *
     * <p>只接受已启用表名，固定索引、Alias及Mapping从配置读取；后台复用T+1串行执行。</p>
     */
    @PostMapping("/rebuildSingleIndex")
    public ResultVO<String> rebuildSingleIndex(@RequestBody RebuildSingleIndexDTO dto) {
        String tableName = dto.getTableName();
        if (StringUtils.isBlank(tableName)) {
            throw new ServiceException("重建表tableName不能为空");
        }
        return ResultVO.successMessage(importTask.rebuildSingleIndex(tableName.trim()));
    }

    /**
     * 人工提交异步统计对账；日期分桶要求date，SINGLE无需日期且只统计全表现状。
     *
     * <p>接口只校验配置和物理索引，不创建持久任务；是否真正执行由单表reconcile配置决定</p>
     */
    @GetMapping("/reconcile")
    public ResultVO<String> reconcile(String tableName, String date) {
        serviceModeManager.requireSyncEnabled();
        if (StringUtils.isBlank(tableName)) {
            throw new ServiceException("对账表tableName不能为空，例如：sano_wallet_coin_record");
        }
        try {
            String normalizedTableName = tableName.trim();
            SyncTableConfig table = importProperties.getTPlusOneTables().stream()
                    .filter(config -> StringUtils.equals(config.getTableName(), normalizedTableName))
                    .findFirst()
                    .orElseThrow(() -> new ServiceException(
                            "ES sync table is disabled or does not exist, tableName=" + normalizedTableName));
            LocalDate reconcileDate = null;
            if (table.getIndexMode() != IndexMode.SINGLE) {
                if (StringUtils.isBlank(date)) {
                    throw new ServiceException("日期分桶对账必须提供date，格式yyyyMMdd");
                }
                reconcileDate = LocalDate.parse(date, IMPORT_DATE_FORMATTER);
            }
            String indexName = EsIndexNameResolver.resolve(table.getIndexMode(), table.getIndexAlias(),
                    table.getFixedIndexName(), reconcileDate);
            if (!indexManager.exists(indexName)) {
                throw new ServiceException("Reconcile physical index does not exist, index=" + indexName);
            }

            reconcileStatisticsService.reconcile(table, reconcileDate);
            return ResultVO.successMessage("对账请求已提交；是否执行由该表reconcile配置决定index=" + indexName);
        } catch (DateTimeParseException error) {
            throw new ServiceException("对账日期格式错误，请使用yyyyMMdd，例如：20260701");
        }
    }

}
