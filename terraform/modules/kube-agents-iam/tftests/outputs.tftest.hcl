# The module's identity outputs. broker_service_account_unique_id is the
# agent service account's numeric unique ID, and names the same account as
# service_account_email. The provider is mocked and the
# account's computed unique_id overridden during plan, so a plan here creates
# nothing.

mock_provider "google" {}

variables {
  project_id = "mgmt-project-1"
}

override_resource {
  target          = google_service_account.agent
  override_during = plan
  values = {
    name      = "projects/mgmt-project-1/serviceAccounts/kubeagents-platform-gsa@mgmt-project-1.iam.gserviceaccount.com"
    email     = "kubeagents-platform-gsa@mgmt-project-1.iam.gserviceaccount.com"
    unique_id = "104857600000000000001"
  }
}

run "the_broker_unique_id_is_the_agent_accounts" {
  command = plan

  assert {
    condition     = output.broker_service_account_unique_id == "104857600000000000001"
    error_message = "broker_service_account_unique_id is ${output.broker_service_account_unique_id}, not the agent account's unique_id"
  }
  assert {
    condition     = output.service_account_email == "kubeagents-platform-gsa@mgmt-project-1.iam.gserviceaccount.com"
    error_message = "the unique ID and the email name different accounts"
  }
}
