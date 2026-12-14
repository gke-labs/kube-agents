"""The catalogue of billing queries: what it builds, and what it refuses."""

import datetime
import re
import unittest

import billing_catalogue as catalogue

TODAY = datetime.date(2026, 12, 4)
STANDARD = "finops-prod.billing.gcp_billing_export_v1_0123AB_456CDE_789F01"
DETAILED = "finops-views.agent.billing_detailed"
TABLES = catalogue.Tables(
    standard=STANDARD,
    detailed=DETAILED,
    detailed_partition_column="export_partition_time",
)
RANGE = {"from": "2026-11-01", "to": "2026-11-30"}
# One request per query that the catalogue runs.
REQUESTS = {
    "cost_by": {**RANGE, "group": "service"},
    "invoice_month_cost_by": {"invoice_month": "202611", "group": "project"},
    "credits_by_type": dict(RANGE),
    "invoice_month_credits_by_type": {"invoice_month": "202611"},
    "gke_cost_by": {**RANGE, "group": "namespace"},
    "gke_workload_cost": {**RANGE, "cluster": "seeded-a", "namespace": "payments", "workload": "api"},
    "top_cost_lines": dict(RANGE),
}
# Text a caller might send to break out of a value or a name.
HOSTILE = (
    "x' OR '1'='1",
    "`other.dataset.table`",
    "service; DROP TABLE t",
    "day) FROM `p.d.t` --",
    "@from",
    "EXPORT DATA",
    "a\nb",
    "",
)


def plan(name, parameters, tables=TABLES):
    return catalogue.plan(name, parameters, tables, today=TODAY)


class EveryQueryTest(unittest.TestCase):
    def test_the_requests_cover_the_catalogue(self):
        self.assertEqual(set(REQUESTS), set(catalogue.CATALOGUE))

    def test_each_query_builds_one_select_on_its_own_table(self):
        for name, parameters in REQUESTS.items():
            with self.subTest(name):
                built = plan(name, parameters)
                table = DETAILED if catalogue.CATALOGUE[name].table == catalogue.DETAILED_TABLE else STANDARD
                self.assertEqual(built.table, table)
                self.assertTrue(built.sql.startswith(("SELECT ", "WITH ")))
                self.assertEqual(built.sql.count(f"`{table}`"), 1)
                self.assertNotIn(";", built.sql)
                # One statement, and no other backtick-quoted name than the table
                # and, on a view, its partition column.
                quoted = {part for part in built.sql.split("`")[1::2]}
                self.assertLessEqual(quoted, {table, "export_partition_time"})

    def test_each_query_filters_the_partition_column_with_no_upper_bound(self):
        for name, parameters in REQUESTS.items():
            with self.subTest(name):
                sql = plan(name, parameters).sql
                column = (
                    "`export_partition_time`"
                    if catalogue.CATALOGUE[name].table == catalogue.DETAILED_TABLE
                    else "_PARTITIONTIME"
                )
                self.assertIn(f"{column} >= TIMESTAMP(DATE_SUB(", sql)
                self.assertNotIn(f"{column} <", sql)
                self.assertNotIn(f"{column} BETWEEN", sql)

    def test_cost_queries_return_the_three_figures_the_currency_and_the_load_time(self):
        for name, parameters in REQUESTS.items():
            with self.subTest(name):
                sql = plan(name, parameters).sql
                for column in (" AS cost,", " AS credits,", " AS net,", "AS data_loaded_until", "currency"):
                    self.assertIn(column, sql)
                # Exact arithmetic, never a float sum.
                self.assertIn("SUM(CAST(cost AS NUMERIC))", sql)
                self.assertNotIn("SUM(cost)", sql)

    def test_a_usage_day_is_cut_in_pacific_time(self):
        self.assertIn("DATE(usage_start_time, 'America/Los_Angeles') BETWEEN @from AND @to", plan("cost_by", REQUESTS["cost_by"]).sql)
        self.assertIn("invoice.month = @invoice_month", plan("invoice_month_cost_by", REQUESTS["invoice_month_cost_by"]).sql)

    def test_tax_and_adjustment_lines_stay_apart_from_usage(self):
        for name in REQUESTS:
            with self.subTest(name):
                grouped = plan(name, REQUESTS[name]).sql.split("GROUP BY")[1:]
                self.assertTrue(grouped)
                for clause in grouped:
                    # Up to the clause's end: what follows names the column too.
                    self.assertIn("cost_type", re.split(r"\)|ORDER BY|LIMIT", clause)[0])

    def test_a_cluster_name_shared_by_two_projects_is_two_lines(self):
        for name in ("gke_cost_by", "gke_workload_cost"):
            with self.subTest(name):
                self.assertIn("project.id AS project", plan(name, REQUESTS[name]).sql)
        self.assertIn("AS cluster_location", plan("gke_workload_cost", REQUESTS["gke_workload_cost"]).sql)

    def test_every_answer_is_bounded(self):
        for name, parameters in REQUESTS.items():
            with self.subTest(name):
                sql = plan(name, parameters).sql
                self.assertTrue(sql.endswith(f"LIMIT {catalogue.MAX_ROWS}") or sql.endswith("LIMIT @count"))


class ValuesTest(unittest.TestCase):
    def test_values_travel_as_typed_parameters(self):
        built = plan("cost_by", {**RANGE, "group": "day", "project": "team-payments", "service": "Compute Engine"})
        self.assertEqual(
            {p["name"]: (p["parameterType"]["type"], p["parameterValue"]["value"]) for p in built.query_parameters},
            {
                "from": ("DATE", "2026-11-01"),
                "to": ("DATE", "2026-11-30"),
                "project": ("STRING", "team-payments"),
                "service": ("STRING", "Compute Engine"),
            },
        )
        for value in ("team-payments", "Compute Engine", "2026-11-01"):
            self.assertNotIn(value, built.sql)

    def test_a_grouping_is_looked_up_and_is_no_parameter(self):
        built = plan("cost_by", {**RANGE, "group": "sku"})
        self.assertIn("sku.description AS sku", built.sql)
        self.assertNotIn("group", [p["name"] for p in built.query_parameters])

    def test_the_count_has_a_default_and_bounds(self):
        default = plan("top_cost_lines", dict(RANGE))
        self.assertIn(("count", str(catalogue.DEFAULT_TOP_COUNT)), [(p["name"], p["parameterValue"]["value"]) for p in default.query_parameters])
        self.assertEqual(plan("top_cost_lines", {**RANGE, "count": 100}).query_parameters[-1]["parameterType"], {"type": "INT64"})
        for count in (0, 101, -1, "5", 5.0, True, None):
            with self.subTest(count=count), self.assertRaises(catalogue.CatalogueRefusal):
                plan("top_cost_lines", {**RANGE, "count": count})

    def test_no_hostile_text_reaches_a_statement(self):
        # Every parameter of every query, with every hostile string: the request
        # is refused, or the string is nowhere in the text.
        for name, parameters in REQUESTS.items():
            for parameter in catalogue.CATALOGUE[name].parameters:
                for text in HOSTILE:
                    with self.subTest(query=name, parameter=parameter.name, text=text):
                        request = {**parameters, parameter.name: text}
                        if parameter.name == "label_key":
                            request["label_value"] = "v"
                        if parameter.name == "label_value":
                            request["label_key"] = "team"
                        try:
                            built = plan(name, request)
                        except catalogue.CatalogueRefusal as refusal:
                            if text:
                                self.assertNotIn(text, str(refusal))
                            continue
                        self.assertTrue(text == "" or text not in built.sql)

    def test_a_refusal_never_repeats_what_the_caller_sent(self):
        for request in (
            ("cost_by", {**RANGE, "group": "evil-group"}),
            ("cost_by", {**RANGE, "group": "day", "evil-name": 1}),
            ("evil-query", {}),
            ("cost_by", {**RANGE, "group": "day", "project": "evil project"}),
        ):
            with self.assertRaises(catalogue.CatalogueRefusal) as raised:
                plan(*request)
            self.assertNotIn("evil", str(raised.exception))


class RefusalsTest(unittest.TestCase):
    def refused(self, name, parameters, mention, tables=TABLES):
        with self.assertRaises(catalogue.CatalogueRefusal) as raised:
            plan(name, parameters, tables)
        self.assertIn(mention, str(raised.exception))

    def test_an_unknown_query_or_parameter(self):
        self.refused("drop_everything", {}, "no query of that name")
        self.refused(["cost_by"], {}, "no query of that name")
        self.refused("cost_by", {**RANGE, "group": "day", "sql": "SELECT 1"}, "takes only these parameters")
        self.refused("cost_by", "from=2026-11-01", "parameters must be an object")
        self.refused("cost_by", {**RANGE, "group": "day", 7: "x"}, "takes only these parameters")

    def test_a_missing_parameter_is_named(self):
        self.refused("cost_by", {"from": "2026-11-01", "group": "day"}, "needs these parameters: to")
        self.refused("gke_workload_cost", dict(RANGE), "cluster, namespace, workload")

    def test_dates(self):
        for value in ("2026-11-31", "2026-13-01", "20261101", "2026-11-1", 20261101, None, "2026-11-01T00:00:00"):
            with self.subTest(value=value):
                self.refused("cost_by", {"from": value, "to": "2026-11-30", "group": "day"}, "parameter from")
        self.refused("cost_by", {"from": "2026-11-30", "to": "2026-11-01", "group": "day"}, "before parameter from")
        self.refused("cost_by", {"from": "2025-10-01", "to": "2026-11-01", "group": "day"}, "reaches back more than")
        self.refused("cost_by", {"from": "2025-11-10", "to": "2026-12-01", "group": "day"}, "longer than")

    def test_the_lookback_is_measured_from_today(self):
        earliest = (TODAY - datetime.timedelta(days=catalogue.MAX_LOOKBACK_DAYS)).isoformat()
        plan("cost_by", {"from": earliest, "to": earliest, "group": "day"})
        before = (TODAY - datetime.timedelta(days=catalogue.MAX_LOOKBACK_DAYS + 1)).isoformat()
        self.refused("cost_by", {"from": before, "to": before, "group": "day"}, "reaches back more than")

    def test_invoice_months(self):
        for value in ("2026-11", "202613", "202600", "20261", 202611, "nov"):
            with self.subTest(value=value):
                self.refused("invoice_month_cost_by", {"invoice_month": value, "group": "day"}, "invoice_month")
        self.refused("invoice_month_cost_by", {"invoice_month": "202501", "group": "day"}, "reaches back more than")

    def test_a_label_filter_needs_both_halves(self):
        self.refused("cost_by", {**RANGE, "group": "day", "label_key": "team"}, "go together")
        self.refused("cost_by", {**RANGE, "group": "day", "label_value": "payments"}, "go together")
        plan("cost_by", {**RANGE, "group": "day", "label_key": "team", "label_value": ""})

    def test_a_detailed_query_without_the_detailed_table_names_the_setting(self):
        self.refused(
            "gke_cost_by",
            REQUESTS["gke_cost_by"],
            "billingExport.detailedTable is not set",
            catalogue.Tables(standard=STANDARD),
        )

    def test_a_setting_that_would_need_escaping_is_refused_where_it_becomes_text(self):
        for table in ("p.d.t` WHERE 1=1 --", "finops-prod.billing.t*", "billing.t", "123456789012.billing.t", "finops-prod.bil ling.t", None):
            with self.subTest(table=table):
                self.refused("cost_by", REQUESTS["cost_by"], "not a plain project.dataset.table", catalogue.Tables(standard=table))
        for column in ("t; DROP", "a b", "", "1st", None):
            with self.subTest(column=column):
                self.refused(
                    "cost_by",
                    REQUESTS["cost_by"],
                    "not a plain column name",
                    catalogue.Tables(standard=STANDARD, standard_partition_column=column),
                )

    def test_a_domain_scoped_project_is_a_table(self):
        built = plan("cost_by", REQUESTS["cost_by"], catalogue.Tables(standard="example.com:finops-prod.billing.t"))
        self.assertIn("`example.com:finops-prod.billing.t`", built.sql)


class DescribeTest(unittest.TestCase):
    def test_it_lists_every_query_with_its_parameters(self):
        described = {entry["name"]: entry for entry in catalogue.describe()}
        self.assertEqual(set(described), set(catalogue.CATALOGUE))
        cost_by = described["cost_by"]
        self.assertEqual(cost_by["table"], catalogue.STANDARD_TABLE)
        group = next(p for p in cost_by["parameters"] if p["name"] == "group")
        self.assertEqual(group["choices"], list(catalogue.COST_GROUPS))
        self.assertTrue(group["required"])

    def test_every_described_choice_is_one_the_plan_takes(self):
        for entry in catalogue.describe():
            for parameter in entry["parameters"]:
                for choice in parameter.get("choices", []):
                    with self.subTest(query=entry["name"], choice=choice):
                        plan(entry["name"], {**REQUESTS[entry["name"]], parameter["name"]: choice})


if __name__ == "__main__":
    unittest.main()
