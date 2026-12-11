#!/usr/bin/env bash
# One time. Monthly cost budget with email alerts at 50% and 100% of actual
# spend. Budgets lag by hours, so this catches a slow leak, not a runaway
# hour. The dead-man's switch (03_deploy.sh) is the real guard.
source "$(dirname "$0")/common.sh"

aws budgets create-budget --account-id "$ACCOUNT_ID" \
  --budget "{\"BudgetName\":\"${PREFIX}\",\"BudgetLimit\":{\"Amount\":\"${BUDGET_USD}\",\"Unit\":\"USD\"},\"TimeUnit\":\"MONTHLY\",\"BudgetType\":\"COST\"}" \
  --notifications-with-subscribers \
  "[{\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":50,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"${ALERT_EMAIL}\"}]},
    {\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":100,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"${ALERT_EMAIL}\"}]}]"
echo "Budget '${PREFIX}' created: \$${BUDGET_USD}/month, alerts to ${ALERT_EMAIL}."
