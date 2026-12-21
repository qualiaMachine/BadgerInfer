#!/usr/bin/env bash
# Once per account. A monthly cost budget that emails at 50% and 100% of
# BUDGET_USD (ec2.env):
#   ./budget.sh you@wisc.edu
# AWS billing data lags by hours, so this is a warning, not a stop. The
# monthly GPU-hour cap (MAX_GPU_HOURS_MONTH) is what stops spending.
source "$(dirname "$0")/common.sh"
email="${1:?usage: ./budget.sh EMAIL}"

if aws budgets describe-budget --account-id "$ACCOUNT_ID" --budget-name "$PREFIX" >/dev/null 2>&1; then
  echo "Budget '${PREFIX}' already exists. To change it: AWS console > Billing > Budgets."
  exit 0
fi
note() { echo "{\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":$1,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"${email}\"}]}"; }
aws budgets create-budget --account-id "$ACCOUNT_ID" \
  --budget "{\"BudgetName\":\"${PREFIX}\",\"BudgetLimit\":{\"Amount\":\"${BUDGET_USD}\",\"Unit\":\"USD\"},\"TimeUnit\":\"MONTHLY\",\"BudgetType\":\"COST\"}" \
  --notifications-with-subscribers "[$(note 50),$(note 100)]"
echo "Budget '${PREFIX}' created: \$${BUDGET_USD}/month, alerts to ${email}."
