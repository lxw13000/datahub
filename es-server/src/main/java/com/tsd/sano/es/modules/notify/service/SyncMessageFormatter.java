package com.tsd.sano.es.modules.notify.service;

import com.tsd.sano.es.modules.notify.model.NotifyMessage;
import com.tsd.sano.es.modules.notify.model.SyncNotifyContext;
import com.tsd.sano.es.modules.reconcile.model.ReconcileResult;
import com.tsd.sano.es.modules.tplusone.model.ImportStopReason;
import org.apache.commons.lang3.StringUtils;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

import java.util.Arrays;
import java.util.Locale;
import java.util.Map;
import java.util.stream.Collectors;

/** 只负责消息展示，不判断或修改同步任务状态。 */
@Component
public class SyncMessageFormatter {

    private static final Map<String, String> TABLE_NAMES = Map.ofEntries(
            Map.entry("sano_wallet_diamond_record", "钻石流水"),
            Map.entry("sano_wallet_coin_record", "金币流水"),
            Map.entry("sano_wallet_diamond_freeze_record", "钻石冻结流水"),
            Map.entry("sano_wallet_lucky_diamond_record_10m", "幸运钻石流水"),
            Map.entry("sano_game_record", "游戏记录"),
            Map.entry("sano_wallet_recharge", "充值记录"),
            Map.entry("sano_wallet_diamond_freeze", "钻石冻结"),
            Map.entry("sano_anchor_data", "主播日数据"),
            Map.entry("sano_proxy_anchor_data", "代理主播日数据"),
            Map.entry("sano_user_data", "用户消费日数据"),
            Map.entry("sano_user_active", "用户活跃日数据")
    );

    private final Environment environment;

    public SyncMessageFormatter(Environment environment) {
        this.environment = environment;
    }

    public NotifyMessage imported(SyncNotifyContext context, Throwable reconcileError) {
        String title = title("⚠️", context.tableName(), reconcileError == null
                ? "导入完成｜未对账" : "导入完成｜对账提交失败");
        StringBuilder body = header(title, context.tableName(), context.indexName());
        appendImportScope(body, context);
        body.append("源数据：").append(number(context.sourceTotal())).append(" 条\n");
        appendProcessing(body, context);
        body.append("对账结果：").append(reconcileError == null ? "未启用对账" : "未执行").append('\n');
        if (reconcileError != null) {
            body.append("失败原因：").append(error(reconcileError.getMessage())).append('\n');
        }
        appendCost(body, context);
        return new NotifyMessage("SUCCESS", context.taskId(), title, body.toString());
    }

    public NotifyMessage failed(SyncNotifyContext context, Throwable taskError, String lastError) {
        String title = title("❌", context.tableName(), "同步失败");
        StringBuilder body = header(title, context.tableName(), context.indexName());
        appendImportScope(body, context);
        appendProcessing(body, context);
        body.append("失败原因：").append(error(taskError == null ? lastError
                : StringUtils.defaultIfBlank(taskError.getMessage(), taskError.getClass().getSimpleName())))
                .append('\n');
        appendCost(body, context);
        return new NotifyMessage("FAILED", context.taskId(), title, body.toString());
    }

    public NotifyMessage paused(SyncNotifyContext context, ImportStopReason reason, int maxRunMinutes) {
        String title = title("⏸️", context.tableName(), "同步暂停");
        StringBuilder body = header(title, context.tableName(), context.indexName());
        appendImportScope(body, context);
        appendProcessing(body, context);
        body.append("暂停原因：").append(reason == ImportStopReason.DRAIN
                ? "部署排空" : "达到运行时长上限（" + maxRunMinutes + " 分钟）").append('\n')
                .append("续跑方式：后续调度从已保存的安全断点继续\n");
        appendCost(body, context);
        return new NotifyMessage("TIMEOUT_PARTIAL", context.taskId(), title, body.toString());
    }

    /** context为空时为人工独立对账，不能宣称完成了一次导入。 */
    public NotifyMessage reconciled(SyncNotifyContext context, ReconcileResult result) {
        boolean processedFailures = context != null && context.failed() != null && context.failed() > 0L;
        String state = switch (result.status()) {
            case MATCHED -> context == null ? "对账一致"
                    : processedFailures ? "对账一致｜本次存在处理失败" : "同步正常";
            case MIS_MATCHED -> "对账存在差异";
            case MYSQL_EMPTY -> "源无数据｜未对账";
            case FAILED -> "对账执行失败";
        };
        String icon = switch (result.status()) {
            case MATCHED -> processedFailures ? "⚠️" : "✅";
            case MYSQL_EMPTY -> "ℹ️";
            case MIS_MATCHED, FAILED -> "⚠️";
        };
        String title = title(icon, result.tableName(), state);
        StringBuilder body = header(title, result.tableName(), result.indexName());
        if (result.status() == ReconcileResult.Status.MIS_MATCHED) {
            appendDifference(body, result);
            body.append('\n');
        }
        if (context != null) {
            appendImportScope(body, context);
            if (context.importDate() == null || result.reconcileDate() == null) {
                // SINGLE的当日导入和全表对账是两个统计范围。
                body.append(context.importDate() == null ? "全量导入：完成（源数据 " : "当日导入：完成（源数据 ")
                        .append(number(context.sourceTotal())).append(" 条）\n");
            }
        } else if (result.reconcileDate() != null) {
            body.append("数据日期：").append(result.reconcileDate()).append('\n');
        }
        if (result.reconcileDate() == null) {
            body.append("对账范围：全表现状\n");
        } else if (context != null && !result.reconcileDate().equals(context.importDate())) {
            body.append("对账范围：").append(result.reconcileDate()).append('\n');
        }
        body.append("MySQL：").append(statisticCount(result.mysql())).append('\n')
                .append("ES：").append(result.status() == ReconcileResult.Status.MYSQL_EMPTY
                        ? "未查询" : statisticCount(result.elasticsearch())).append('\n');
        switch (result.status()) {
            case MATCHED -> body.append("对账结果：一致\n");
            case MIS_MATCHED -> {
                body.append("差异原因：待核实\n");
                if (result.mysql().count() == result.elasticsearch().count()) {
                    body.append("MySQL ID范围：").append(idRange(result.mysql())).append('\n')
                            .append("ES ID范围：").append(idRange(result.elasticsearch())).append('\n');
                }
            }
            case MYSQL_EMPTY -> body.append("对账结果：MySQL 无数据，未对账\n");
            case FAILED -> body.append("失败原因：").append(error(result.error())).append('\n');
        }
        if (context != null) {
            if (processedFailures) {
                appendProcessing(body, context);
            }
            appendCost(body, context);
        }
        return new NotifyMessage("RECONCILE_" + result.status().name(), result.indexName(), title, body.toString());
    }

    private void appendDifference(StringBuilder body, ReconcileResult result) {
        long difference = result.mysql().count() - result.elasticsearch().count();
        if (difference == 0L) {
            body.append("数量一致，但最小或最大 ID 不一致\n");
        } else {
            body.append("ES 比 MySQL ").append(difference > 0L ? "少 " : "多 ")
                    .append(number(Math.abs(difference))).append(" 条\n");
        }
    }

    private String title(String icon, String tableName, String state) {
        String profiles = Arrays.stream(environment.getActiveProfiles()).map(profile -> switch (profile) {
            case "prod" -> "正式";
            case "test" -> "测试";
            case "dev", "develop" -> "开发";
            default -> profile;
        }).distinct().collect(Collectors.joining("/"));
        return icon + "【" + StringUtils.defaultIfBlank(profiles, "未标注环境") + "】"
                + TABLE_NAMES.getOrDefault(tableName, tableName) + "｜" + state;
    }

    private StringBuilder header(String title, String tableName, String indexName) {
        return new StringBuilder(320).append(title).append('\n')
                .append("表：").append(tableName).append('\n')
                .append("索引：").append(indexName).append("\n\n");
    }

    private void appendImportScope(StringBuilder body, SyncNotifyContext context) {
        if (context.importDate() == null) {
            body.append("同步范围：全量初始化\n");
        } else {
            body.append("数据日期：").append(context.importDate()).append('\n');
        }
    }

    private void appendProcessing(StringBuilder body, SyncNotifyContext context) {
        // 没有返回统计时显示未知，不把默认零值当成实际结果。
        body.append("本次处理：");
        if (context.success() == null || context.failed() == null) {
            body.append("未获取（详见日志）\n");
        } else {
            body.append("成功 ").append(number(context.success())).append(" 条，失败 ")
                    .append(number(context.failed())).append(" 条\n");
        }
    }

    private void appendCost(StringBuilder body, SyncNotifyContext context) {
        Long millis = context.costMs();
        body.append("导入耗时：");
        if (millis == null) {
            body.append("未获取");
        } else if (millis > 0L && millis < 1_000L) {
            body.append("不足 1 秒");
        } else {
            long seconds = Math.max(0L, Math.round(millis / 1_000D));
            if (seconds >= 60L) {
                body.append(seconds / 60L).append(" 分 ");
            }
            body.append(seconds % 60L).append(" 秒");
        }
        body.append('\n');
    }

    private String statisticCount(ReconcileResult.Statistics statistics) {
        return statistics == null ? "未获取" : number(statistics.count()) + " 条";
    }

    private String idRange(ReconcileResult.Statistics statistics) {
        return statistics.minId() + " ~ " + statistics.maxId();
    }

    private String number(long value) {
        return String.format(Locale.ROOT, "%,d", value);
    }

    private String error(String message) {
        return StringUtils.left(StringUtils.defaultIfBlank(message, "未获取（详见日志）")
                .replaceAll("\\s+", " "), 500);
    }
}
