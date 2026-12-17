package com.tsd.sano.es.modules.notify.model;

import com.tsd.sano.es.modules.tplusone.model.ImportStatistics;
import com.tsd.sano.es.modules.tplusone.model.SanoImportTask;

import java.time.Duration;
import java.time.LocalDate;
import java.time.format.DateTimeFormatter;

/** 本次导入的通知快照；异步对账不持有可变任务或计数器。 */
public record SyncNotifyContext(
        String taskId,
        String tableName,
        String indexName,
        LocalDate importDate,
        long sourceTotal,
        Long success,
        Long failed,
        Long costMs
) {
    public static SyncNotifyContext from(SanoImportTask task, ImportStatistics statistics) {
        Long costMs = task.getStartedAt() == null || task.getFinishedAt() == null ? null
                : Duration.between(task.getStartedAt(), task.getFinishedAt()).toMillis();
        return new SyncNotifyContext(task.getTaskId(), task.getTableName(), task.getIndexName(),
                task.getImportDate() == null ? null
                        : LocalDate.parse(task.getImportDate(), DateTimeFormatter.BASIC_ISO_DATE),
                task.getTotalCount(),
                statistics == null ? null : statistics.getSuccess().get(),
                statistics == null ? null : statistics.getFailed().get(),
                costMs);
    }
}
