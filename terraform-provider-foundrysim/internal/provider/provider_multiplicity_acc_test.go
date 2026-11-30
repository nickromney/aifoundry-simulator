package provider

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"testing"

	"github.com/hashicorp/terraform-plugin-testing/helper/acctest"
	"github.com/hashicorp/terraform-plugin-testing/helper/resource"
	"github.com/hashicorp/terraform-plugin-testing/terraform"
)

// These acceptance tests prove that a configuration can declare zero, one or
// many of each resource kind, by adding and removing resources. Every step is
// checked against the simulator's management API over plain HTTP, not only
// against Terraform state.

// rawRequest calls the management API without the provider's client.
func rawRequest(t *testing.T, method, path, body string) (int, map[string]any) {
	t.Helper()
	url := strings.TrimRight(os.Getenv("FOUNDRYSIM_ENDPOINT"), "/") + "/foundry/management/" + path
	var reader io.Reader
	if body != "" {
		reader = strings.NewReader(body)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("X-Foundry-Admin-Key", os.Getenv("FOUNDRYSIM_ADMIN_KEY"))
	if body != "" {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var out map[string]any
	_ = json.Unmarshal(raw, &out)
	return resp.StatusCode, out
}

// census is the set of names the simulator reports for each listable kind.
type census struct{ deployments, filters, blocklists map[string]bool }

func takeCensus(t *testing.T) census {
	t.Helper()
	c := census{map[string]bool{}, map[string]bool{}, map[string]bool{}}
	code, status := rawRequest(t, "GET", "status", "")
	if code != 200 {
		t.Fatalf("GET status = %d", code)
	}
	for _, n := range status["content_filters"].([]any) {
		c.filters[n.(string)] = true
	}
	for _, n := range status["blocklists"].([]any) {
		c.blocklists[n.(string)] = true
	}
	code, body := rawRequest(t, "GET", "deployments", "")
	if code != 200 {
		t.Fatalf("GET deployments = %d", code)
	}
	for _, d := range body["deployments"].([]any) {
		c.deployments[d.(map[string]any)["name"].(string)] = true
	}
	return c
}

// extra returns the names in now that were not in base, sorted.
func extra(now, base map[string]bool) []string {
	var out []string
	for n := range now {
		if !base[n] {
			out = append(out, n)
		}
	}
	sort.Strings(out)
	return out
}

func sameNames(got, want []string) bool {
	want = append([]string{}, want...)
	sort.Strings(want)
	return strings.Join(got, ",") == strings.Join(want, ",")
}

// expectation lists what must exist beyond the baseline. Items are
// "blocklist/item" and are probed by GET, as there is no item listing in
// the management API; absentItems must answer 404.
type expectation struct {
	deployments, filters, blocklists []string
	items, absentItems               []string
}

func itemPath(item string) string {
	return "blocklists/" + strings.Replace(item, "/", "/items/", 1)
}

func checkSimulator(t *testing.T, base census, want expectation) resource.TestCheckFunc {
	return func(*terraform.State) error {
		now := takeCensus(t)
		for _, k := range []struct {
			kind      string
			now, base map[string]bool
			want      []string
		}{
			{"deployments", now.deployments, base.deployments, want.deployments},
			{"content filters", now.filters, base.filters, want.filters},
			{"blocklists", now.blocklists, base.blocklists, want.blocklists},
		} {
			if got := extra(k.now, k.base); !sameNames(got, k.want) {
				return fmt.Errorf("%s beyond baseline = %v, want %v", k.kind, got, k.want)
			}
			for n := range k.base {
				if !k.now[n] {
					return fmt.Errorf("baseline %s %q has disappeared", k.kind, n)
				}
			}
		}
		for _, item := range want.items {
			if code, _ := rawRequest(t, "GET", itemPath(item), ""); code != 200 {
				return fmt.Errorf("item %s: GET = %d, want 200", item, code)
			}
		}
		for _, item := range want.absentItems {
			if code, _ := rawRequest(t, "GET", itemPath(item), ""); code != 404 {
				return fmt.Errorf("item %s: GET = %d, want 404", item, code)
			}
		}
		return nil
	}
}

func names(prefix string, n int) []string {
	var out []string
	for i := 0; i < n; i++ {
		out = append(out, fmt.Sprintf("%s%d", prefix, i))
	}
	return out
}

// needSimulator skips a test that talks to the simulator before it creates
// anything, when the acceptance tests are not enabled.
func needSimulator(t *testing.T) {
	t.Helper()
	if os.Getenv("TF_ACC") == "" {
		t.Skip("Acceptance tests skipped unless env 'TF_ACC' set")
	}
}

func randomSuffix() string {
	return strings.ToLower(acctest.RandStringFromCharSet(6, acctest.CharSetAlpha))
}

// multiplicity describes one resource kind: its config for n copies and what
// the simulator must then hold.
type multiplicity struct {
	kind   string
	config func(suffix string, n int) string
	want   func(suffix string, n int) expectation
}

func multiplicities() []multiplicity {
	return []multiplicity{
		{
			kind: "deployment",
			config: func(s string, n int) string {
				return fmt.Sprintf(`
resource "foundrysim_deployment" "many" {
  count = %d
  name  = "mdep-%s-${count.index}"
  model = "gpt-4o-mini"
}
`, n, s)
			},
			want: func(s string, n int) expectation { return expectation{deployments: names("mdep-"+s+"-", n)} },
		},
		{
			kind: "content_filter",
			config: func(s string, n int) string {
				return fmt.Sprintf(`
resource "foundrysim_content_filter" "many" {
  count = %d
  name  = "mflt-%s-${count.index}"
}
`, n, s)
			},
			want: func(s string, n int) expectation { return expectation{filters: names("mflt-"+s+"-", n)} },
		},
		{
			kind: "blocklist",
			config: func(s string, n int) string {
				return fmt.Sprintf(`
resource "foundrysim_blocklist" "many" {
  count = %d
  name  = "mbl-%s-${count.index}"
}
`, n, s)
			},
			want: func(s string, n int) expectation { return expectation{blocklists: names("mbl-"+s+"-", n)} },
		},
		{
			kind: "blocklist_item",
			config: func(s string, n int) string {
				return fmt.Sprintf(`
resource "foundrysim_blocklist" "parent" {
  name = "mitems-%[2]s"
}

resource "foundrysim_blocklist_item" "many" {
  count          = %[1]d
  blocklist_name = foundrysim_blocklist.parent.name
  item_id        = "item-${count.index}"
  text           = "term-${count.index}"
}
`, n, s)
			},
			want: func(s string, n int) expectation {
				var items, absent []string
				for i := 0; i < 3; i++ {
					id := fmt.Sprintf("mitems-%s/item-%d", s, i)
					if i < n {
						items = append(items, id)
					} else {
						absent = append(absent, id)
					}
				}
				return expectation{blocklists: []string{"mitems-" + s}, items: items, absentItems: absent}
			},
		},
	}
}

// TestAccZeroOneManyOfEachKind steps every kind through 0, 1, 2 and 0
// resources with count, checking the simulator's own lists at each step and
// that the baseline is intact after the final destroy.
func TestAccZeroOneManyOfEachKind(t *testing.T) {
	needSimulator(t)
	for _, m := range multiplicities() {
		t.Run(m.kind, func(t *testing.T) {
			suffix := randomSuffix()
			base := takeCensus(t)
			step := func(n int) resource.TestStep {
				return resource.TestStep{Config: m.config(suffix, n), Check: checkSimulator(t, base, m.want(suffix, n))}
			}
			resource.Test(t, resource.TestCase{
				ProtoV6ProviderFactories: factories,
				Steps:                    []resource.TestStep{step(0), step(1), step(2), step(0)},
			})
			// resource.Test has destroyed whatever remained.
			if err := checkSimulator(t, base, expectation{absentItems: m.want(suffix, 0).absentItems})(nil); err != nil {
				t.Fatalf("after destroy: %v", err)
			}
		})
	}
}

// TestAccForEachViaCLI declares blocklists, items, filters and deployments
// with for_each and adds and removes keys.
//
// terraform-plugin-testing cannot run this: its state shim fails on any
// for_each resource with "for_each is not supported" (helper/resource/
// state_shim.go), whatever the checks. So this test builds the provider,
// points the terraform CLI at it with dev_overrides, and drives init-less
// apply, plan and destroy itself. The simulator is checked over HTTP as in
// the other tests, and every apply is followed by a plan that must be empty.
func TestAccForEachViaCLI(t *testing.T) {
	needSimulator(t)
	if _, err := exec.LookPath("terraform"); err != nil {
		t.Skip("terraform binary not found")
	}
	suffix := randomSuffix()
	base := takeCensus(t)
	dir := t.TempDir()
	bin := t.TempDir()
	build := exec.Command("go", "build", "-o", filepath.Join(bin, "terraform-provider-foundrysim"), "../..")
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("go build: %v\n%s", err, out)
	}
	rc := filepath.Join(bin, "dev.tfrc")
	rcBody := fmt.Sprintf("provider_installation {\n  dev_overrides {\n    \"nickromney/foundrysim\" = %q\n  }\n  direct {}\n}\n", bin)
	if err := os.WriteFile(rc, []byte(rcBody), 0o600); err != nil {
		t.Fatal(err)
	}
	tf := func(args ...string) ([]byte, error) {
		cmd := exec.Command("terraform", append([]string{"-chdir=" + dir}, args...)...)
		cmd.Env = append(os.Environ(), "TF_CLI_CONFIG_FILE="+rc, "TF_IN_AUTOMATION=1")
		return cmd.CombinedOutput()
	}
	t.Cleanup(func() { _, _ = tf("destroy", "-auto-approve", "-input=false") })

	config := func(keys ...string) string {
		quoted := make([]string, len(keys))
		for i, k := range keys {
			quoted[i] = fmt.Sprintf("%q", k)
		}
		return fmt.Sprintf(`
terraform {
  required_providers {
    foundrysim = { source = "nickromney/foundrysim" }
  }
}

locals {
  keys = toset([%[1]s])
}

resource "foundrysim_blocklist" "each" {
  for_each = local.keys
  name     = "fbl-%[2]s-${each.key}"
}

resource "foundrysim_blocklist_item" "each" {
  for_each       = local.keys
  blocklist_name = foundrysim_blocklist.each[each.key].name
  item_id        = "i-${each.key}"
  text           = "t-${each.key}"
}

resource "foundrysim_content_filter" "each" {
  for_each   = local.keys
  name       = "fflt-%[2]s-${each.key}"
  blocklists = [foundrysim_blocklist.each[each.key].name]
}

resource "foundrysim_deployment" "each" {
  for_each       = local.keys
  name           = "fdep-%[2]s-${each.key}"
  model          = "gpt-4o-mini"
  content_filter = foundrysim_content_filter.each[each.key].name
}
`, strings.Join(quoted, ", "), suffix)
	}
	want := func(keys ...string) expectation {
		var e expectation
		for _, k := range []string{"a", "b"} {
			item := fmt.Sprintf("fbl-%s-%s/i-%s", suffix, k, k)
			if !strings.Contains(strings.Join(keys, ","), k) {
				e.absentItems = append(e.absentItems, item)
				continue
			}
			e.deployments = append(e.deployments, "fdep-"+suffix+"-"+k)
			e.filters = append(e.filters, "fflt-"+suffix+"-"+k)
			e.blocklists = append(e.blocklists, "fbl-"+suffix+"-"+k)
			e.items = append(e.items, item)
		}
		return e
	}
	for _, keys := range [][]string{{}, {"a"}, {"a", "b"}, {"b"}, {}} {
		if err := os.WriteFile(filepath.Join(dir, "main.tf"), []byte(config(keys...)), 0o600); err != nil {
			t.Fatal(err)
		}
		if out, err := tf("apply", "-auto-approve", "-input=false"); err != nil {
			t.Fatalf("keys %v: apply: %v\n%s", keys, err, out)
		}
		if err := checkSimulator(t, base, want(keys...))(nil); err != nil {
			t.Fatalf("keys %v: %v", keys, err)
		}
		if out, err := tf("plan", "-detailed-exitcode", "-input=false"); err != nil {
			t.Fatalf("keys %v: plan after apply is not empty: %v\n%s", keys, err, out)
		}
	}
	if out, err := tf("destroy", "-auto-approve", "-input=false"); err != nil {
		t.Fatalf("destroy: %v\n%s", err, out)
	}
	if err := checkSimulator(t, base, expectation{absentItems: want().absentItems})(nil); err != nil {
		t.Fatalf("after destroy: %v", err)
	}
}

// chainConfig declares n chains, each: a blocklist with two items, a content
// filter using the blocklist and a chat deployment using the filter.
func chainConfig(suffix string, n int) string {
	return fmt.Sprintf(`
resource "foundrysim_blocklist" "chain" {
  count = %[1]d
  name  = "cbl-%[2]s-${count.index}"
}

resource "foundrysim_blocklist_item" "first" {
  count          = %[1]d
  blocklist_name = foundrysim_blocklist.chain[count.index].name
  item_id        = "first"
  text           = "one-${count.index}"
}

resource "foundrysim_blocklist_item" "second" {
  count          = %[1]d
  blocklist_name = foundrysim_blocklist.chain[count.index].name
  item_id        = "second"
  text           = "two-${count.index}"
}

resource "foundrysim_content_filter" "chain" {
  count      = %[1]d
  name       = "cflt-%[2]s-${count.index}"
  blocklists = [foundrysim_blocklist.chain[count.index].name]
}

resource "foundrysim_deployment" "chain" {
  count          = %[1]d
  name           = "cdep-%[2]s-${count.index}"
  model          = "gpt-4o-mini"
  content_filter = foundrysim_content_filter.chain[count.index].name
}
`, n, suffix)
}

func chainWant(suffix string, n int) expectation {
	e := expectation{
		deployments: names("cdep-"+suffix+"-", n),
		filters:     names("cflt-"+suffix+"-", n),
		blocklists:  names("cbl-"+suffix+"-", n),
	}
	for i := 0; i < 2; i++ {
		for _, id := range []string{"first", "second"} {
			item := fmt.Sprintf("cbl-%s-%d/%s", suffix, i, id)
			if i < n {
				e.items = append(e.items, item)
			} else {
				e.absentItems = append(e.absentItems, item)
			}
		}
	}
	return e
}

// TestAccSeveralCrossReferencedChains removes a whole chain in one apply.
// The simulator refuses a filter delete while a deployment uses it, and a
// blocklist delete while a filter uses it, so success proves Terraform
// deleted deployment, then filter, then blocklist.
func TestAccSeveralCrossReferencedChains(t *testing.T) {
	needSimulator(t)
	suffix := randomSuffix()
	base := takeCensus(t)
	resource.Test(t, resource.TestCase{
		ProtoV6ProviderFactories: factories,
		Steps: []resource.TestStep{
			{
				Config: chainConfig(suffix, 2),
				Check: resource.ComposeAggregateTestCheckFunc(
					checkSimulator(t, base, chainWant(suffix, 2)),
					checkServer(t, "deployments/cdep-"+suffix+"-0", "content_filter", "cflt-"+suffix+"-0"),
					checkServer(t, "deployments/cdep-"+suffix+"-1", "content_filter", "cflt-"+suffix+"-1"),
				),
			},
			{Config: chainConfig(suffix, 1), Check: checkSimulator(t, base, chainWant(suffix, 1))},
			{Config: chainConfig(suffix, 2), Check: checkSimulator(t, base, chainWant(suffix, 2))},
			{Config: chainConfig(suffix, 0), Check: checkSimulator(t, base, chainWant(suffix, 0))},
		},
	})
	if err := checkSimulator(t, base, expectation{absentItems: chainWant(suffix, 0).absentItems})(nil); err != nil {
		t.Fatalf("after destroy: %v", err)
	}
}

// TestAccRefusedDeleteIsAnError: the simulator answers 409 when a blocklist
// is still used by a content filter that Terraform does not know about. The
// apply must fail and carry the simulator's explanation.
func TestAccRefusedDeleteIsAnError(t *testing.T) {
	needSimulator(t)
	suffix := randomSuffix()
	blocklist := "refused-bl-" + suffix
	filter := "refused-flt-" + suffix
	base := takeCensus(t)
	t.Cleanup(func() { // leave nothing behind, whatever happened
		rawRequest(t, "DELETE", "content-filters/"+filter, "")
		rawRequest(t, "DELETE", "blocklists/"+blocklist, "")
	})
	withBlocklist := fmt.Sprintf(`
resource "foundrysim_blocklist" "held" {
  name = %q
}
`, blocklist)
	none := "# no resources\n"

	resource.Test(t, resource.TestCase{
		ProtoV6ProviderFactories: factories,
		Steps: []resource.TestStep{
			{Config: withBlocklist, Check: checkSimulator(t, base, expectation{blocklists: []string{blocklist}})},
			{
				PreConfig: func() {
					code, body := rawRequest(t, "PUT", "content-filters/"+filter, fmt.Sprintf(`{"blocklists": [%q]}`, blocklist))
					if code != 201 {
						t.Fatalf("out-of-band filter PUT = %d %v", code, body)
					}
				},
				Config: none,
				ExpectError: regexp.MustCompile(`(?s)Cannot\s+delete\s+blocklists/` + regexp.QuoteMeta(blocklist) +
					`.*HTTP\s+409.*Blocklist\s+'` + regexp.QuoteMeta(blocklist) + `'\s+is\s+used\s+by\s+content\s+filter\(s\)\s+\['` +
					regexp.QuoteMeta(filter) + `'\]`),
			},
			{
				PreConfig: func() {
					if code, _ := rawRequest(t, "DELETE", "content-filters/"+filter, ""); code != 204 {
						t.Fatalf("out-of-band filter DELETE = %d", code)
					}
				},
				Config: none,
				Check:  checkSimulator(t, base, expectation{}),
			},
		},
	})
	if err := checkSimulator(t, base, expectation{})(nil); err != nil {
		t.Fatalf("after test: %v", err)
	}
}

// TestAccOmittedContentFilterMeansNoFilter pins the difference from the
// config file: a deployment resource without content_filter is stored with
// no filter, while a raw PUT body that omits the key gets "default".
func TestAccOmittedContentFilterMeansNoFilter(t *testing.T) {
	needSimulator(t)
	suffix := randomSuffix()
	name := "nofilter-" + suffix
	rawName := "rawdefault-" + suffix
	t.Cleanup(func() { rawRequest(t, "DELETE", "deployments/"+rawName, "") })
	config := fmt.Sprintf(`
resource "foundrysim_deployment" "plain" {
  name  = %q
  model = "gpt-4o-mini"
}
`, name)
	resource.Test(t, resource.TestCase{
		ProtoV6ProviderFactories: factories,
		Steps: []resource.TestStep{{
			Config: config,
			Check: resource.ComposeAggregateTestCheckFunc(
				resource.TestCheckNoResourceAttr("foundrysim_deployment.plain", "content_filter"),
				checkServer(t, "deployments/"+name, "content_filter", nil),
				func(*terraform.State) error {
					if code, _ := rawRequest(t, "PUT", "deployments/"+rawName, `{"model": "gpt-4o-mini"}`); code != 201 {
						return fmt.Errorf("raw PUT = %d", code)
					}
					return checkServer(t, "deployments/"+rawName, "content_filter", "default")(nil)
				},
			),
		}},
	})
}
