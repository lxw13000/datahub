package com.tsd.sano.es.modules.tplusone.service;

import com.tsd.sano.es.modules.config.EsImportProperties;
import com.tsd.sano.es.modules.notify.model.NotifyMessage;
import com.tsd.sano.es.modules.notify.model.SyncNotifyContext;
import com.tsd.sano.es.modules.notify.service.SyncMessageFormatter;
import com.tsd.sano.es.modules.notify.service.NotifyService;
import com.tsd.sano.es.modules.tplusone.model.ImportStatistics;
import com.tsd.sano.es.modules.tplusone.model.HistoryImportResult;
import com.tsd.sano.es.modules.tplusone.model.SanoImportTask;
import org.apache.commons.lang3.StringUtils;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;

/**
 * T+1任务及人工历史导入的业务通知服务。
 *
 * <p>本服务决定T+1任务通知的标题和正文，公共NotifyService只负责通道分发。
 * 消息组装或发送异常只记录日志，不改变持久任务状态或人工历史执行结果。</p>
 */
@Service
public class TPlusOneNotifyService {

    private static final Logger log = LoggerFactory.getLogger(TPlusOneNotifyService.class);

    /** T+1消息标题前缀。 */
    private static final String SUBJECT_PREFIX = "[SANO-ES]";

    /** 同步参数，用于超时通知展示任务运行上限。 */
    private final EsImportProperties properties;

    /** 公共通知通道服务。 */
    private final NotifyService notifyService;

    private final SyncMessageFormatter messageFormatter;

    /**
     * 注入同步参数和公共通知服务。
     */
    public TPlusOneNotifyService(EsImportProperties properties, NotifyService notifyService,
                                SyncMessageFormatter messageFormatter) {
        this.properties = properties;
        this.notifyService = notifyService;
        this.messageFormatter = messageFormatter;
    }

    /** 对账未提交时也报告导入结果，不改变已保存的成功状态。 */
    public void notifyReconcileUnavailable(SanoImportTask task, ImportStatistics statistics, Throwable error) {
        try {
            notifyService.send(messageFormatter.imported(SyncNotifyContext.from(task, statistics), error));
        } catch (Exception notifyError) {
            log.error("===> ES-TPlusOne notify import result failed. taskId={}, error={}",
                    taskId(task), notifyError.getMessage(), notifyError);
        }
    }

    public void notifyFailed(SanoImportTask task, ImportStatistics statistics, Throwable taskError) {
        try {
            notifyService.send(messageFormatter.failed(
                    SyncNotifyContext.from(task, statistics), taskError, task.getLastError()));
        } catch (Exception error) {
            log.error("===> ES-TPlusOne notify failure failed before send. taskId={}, error={}",
                    taskId(task), error.getMessage(), error);
        }
    }

    public void notifyTimeoutPartial(SanoImportTask task, ImportStatistics statistics) {
        try {
            notifyService.send(messageFormatter.paused(SyncNotifyContext.from(task, statistics),
                    statistics == null ? null : statistics.getStopReason(),
                    properties.getTPlusOne().getMaxRunMinutes()));
        } catch (Exception error) {
            log.error("===> ES-TPlusOne notify timeout partial failed before send. taskId={}, error={}",
                    taskId(task), error.getMessage(), error);
        }
    }

    /**
     * 人工历史导入只发送一份范围汇总，不逐日发送任务通知；通知失败不影响运行令牌释放。
     */
    public void notifyHistoryResult(HistoryImportResult result) {
        try {
            String statusText = switch (result.getStatus()) {
                case SUCCESS -> "成功";
                case STOPPED -> "已停止，需人工继续";
                case FAILED -> "失败";
            };
            String title = SUBJECT_PREFIX + " ES历史导入" + statusText + " " + result.getTableName();
            String content = new StringBuilder(512)
                    .append(title).append('\n')
                    .append("操作ID：").append(result.getOperationId()).append('\n')
                    .append("表名：").append(result.getTableName()).append('\n')
                    .append("请求范围：").append(result.getStartDate()).append(" ~ ").append(result.getEndDate()).append('\n')
                    .append("结果：").append(statusText).append('\n')
                    .append("已完成日期数：").append(result.getCompletedDays()).append('\n')
                    .append("最后完成日期：").append(result.getLastCompletedDate() == null
                            ? "无" : result.getLastCompletedDate()).append('\n')
                    .append("中断日期：").append(result.getStatus() == HistoryImportResult.Status.SUCCESS
                            ? "无" : result.getCurrentDate()).append('\n')
                    .append("已返回处理成功：").append(result.getSuccessCount()).append('\n')
                    .append("已返回处理失败：").append(result.getFailedCount()).append('\n')
                    .append("耗时ms：").append(result.getCostMs()).append('\n')
                    .append("说明：不写任务文档，不自动续跑；失败当日未返回的部分统计不计入汇总。")
                    .append("停止后请从中断日期重新提交，不确定进度时可重复提交原范围覆盖写入。")
                    .append(result.getError() == null ? "" : "\n原因：" + StringUtils.left(result.getError(), 800))
                    .toString();
            notifyService.send(new NotifyMessage("HISTORY_IMPORT_" + result.getStatus().name(),
                    result.getOperationId(), title, content));
        } catch (Exception error) {
            log.error("===> ES-TPlusOne history notify failed. operationId={}, error={}",
                    result.getOperationId(), error.getMessage(), error);
        }
    }

    /**
     * 安全获取任务ID，避免通知异常日志再次触发空指针。
     */
    private String taskId(SanoImportTask task) {
        return task == null ? "null" : task.getTaskId();
    }
}
