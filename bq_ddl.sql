CREATE SCHEMA IF NOT EXISTS `dev-at-cf.clickup`;

CREATE TABLE IF NOT EXISTS `dev-at-cf.clickup.appointments` (
  task_id STRING NOT NULL,
  team_id STRING,
  list_id STRING,
  task_name STRING,
  status STRING,
  task_url STRING,
  date_created TIMESTAMP,
  due_date TIMESTAMP,
  appointment_type_index INT64,
  appointment_type_name STRING,
  appointment_type_id STRING,
  isa STRING,
  isa_source STRING,
  isa_option_id STRING,
  isa_option_index INT64
)
PARTITION BY DATE(date_created)
CLUSTER BY team_id, list_id;