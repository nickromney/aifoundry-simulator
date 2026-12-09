package provider

import (
	"context"
	"encoding/json"
	"maps"
	"os"
	"slices"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/defaults"
)

// The simulator's side of the contract, written by its own test suite from
// the running app (tests/test_provider_contract.py keeps the file current).
const contractPath = "../../../contracts/management_resources.json"

type contractKind struct {
	Path   string                   `json:"path"`
	Fields map[string]contractField `json:"fields"`
}

type contractField struct {
	Required    bool     `json:"required"`
	Omitted     any      `json:"omitted"`       // what the server stores when the body leaves the field out
	AcceptsNull bool     `json:"accepts_null"`  // whether a PUT may send an explicit null
	NullReadsAs any      `json:"null_reads_as"` // what a GET returns after that
	Attributes  []string `json:"attributes"`    // keys of an object field
}

// wire is the resource's URL template and the fields it sends on PUT.
func (r *managedResource[T]) wire() (string, []string) {
	var body []string
	for _, f := range r.codec.fields {
		if f.role == roleBody {
			body = append(body, f.name)
		}
	}
	return r.spec.path, body
}

func loadContract(t *testing.T) map[string]contractKind {
	t.Helper()
	file, err := os.Open(contractPath)
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	decoder := json.NewDecoder(file)
	decoder.UseNumber()
	var contract map[string]contractKind
	if err := decoder.Decode(&contract); err != nil {
		t.Fatal(err)
	}
	return contract
}

// schemaDefault is the value Terraform plans, and so the provider sends, when
// configuration leaves the attribute out.
func schemaDefault(t *testing.T, attribute schema.Attribute) (attr.Value, bool) {
	t.Helper()
	ctx := context.Background()
	switch a := attribute.(type) {
	case schema.StringAttribute:
		if a.Default != nil {
			var resp defaults.StringResponse
			a.Default.DefaultString(ctx, defaults.StringRequest{}, &resp)
			return resp.PlanValue, true
		}
	case schema.BoolAttribute:
		if a.Default != nil {
			var resp defaults.BoolResponse
			a.Default.DefaultBool(ctx, defaults.BoolRequest{}, &resp)
			return resp.PlanValue, true
		}
	case schema.Int64Attribute:
		if a.Default != nil {
			var resp defaults.Int64Response
			a.Default.DefaultInt64(ctx, defaults.Int64Request{}, &resp)
			return resp.PlanValue, true
		}
	case schema.ListAttribute:
		if a.Default != nil {
			var resp defaults.ListResponse
			a.Default.DefaultList(ctx, defaults.ListRequest{}, &resp)
			return resp.PlanValue, true
		}
	case schema.SingleNestedAttribute:
		if a.Default != nil {
			var resp defaults.ObjectResponse
			a.Default.DefaultObject(ctx, defaults.ObjectRequest{}, &resp)
			return resp.PlanValue, true
		}
	default:
		t.Fatalf("unsupported attribute type %T", attribute)
	}
	return nil, false
}

func sameJSON(t *testing.T, a, b any) bool {
	t.Helper()
	left, err := json.Marshal(a)
	if err != nil {
		t.Fatal(err)
	}
	right, err := json.Marshal(b)
	if err != nil {
		t.Fatal(err)
	}
	return string(left) == string(right)
}

// Every resource must agree with the simulator on its URL, its body fields,
// which of them are required, and the value an omitted one takes. This is the
// unit-test stand-in for `make testacc`, which needs terraform and a running
// simulator: it cannot prove a plan applies, but it does catch the two sides
// drifting apart.
func TestEveryResourceMatchesTheSimulatorContract(t *testing.T) {
	ctx := context.Background()
	contract := loadContract(t)
	seen := map[string]bool{}
	for _, factory := range resources {
		r := factory()
		var meta resource.MetadataResponse
		r.Metadata(ctx, resource.MetadataRequest{}, &meta)
		name := meta.TypeName[1:] // Metadata prefixes "_" to the provider's (empty) name
		seen[name] = true
		t.Run(name, func(t *testing.T) {
			want, ok := contract[name]
			if !ok {
				t.Fatalf("the simulator has no %q kind", name)
			}
			path, body := r.(interface{ wire() (string, []string) }).wire()
			if path != want.Path {
				t.Errorf("path %q, simulator serves %q", path, want.Path)
			}
			slices.Sort(body)
			if fields := slices.Sorted(maps.Keys(want.Fields)); !slices.Equal(body, fields) {
				t.Fatalf("provider sends %v\nsimulator takes %v", body, fields)
			}

			var resp resource.SchemaResponse
			r.Schema(ctx, resource.SchemaRequest{}, &resp)
			for _, field := range body {
				attribute, server := resp.Schema.Attributes[field], want.Fields[field]
				if attribute.IsRequired() != server.Required {
					t.Errorf("%s: required is %t, simulator says %t", field, attribute.IsRequired(), server.Required)
				}
				if value, ok := schemaDefault(t, attribute); ok {
					sent, err := toJSON(value)
					if err != nil {
						t.Fatal(err)
					}
					if !sameJSON(t, sent, server.Omitted) {
						t.Errorf("%s: defaults to %v, simulator defaults to %v", field, sent, server.Omitted)
					}
				} else if attribute.IsOptional() && !attribute.IsComputed() {
					// Left out of configuration it is planned, and sent, as null.
					if !server.AcceptsNull || server.NullReadsAs != nil {
						t.Errorf("%s: optional with no default, but the simulator does not store a null as null", field)
					}
				}
				if nested, ok := attribute.(schema.SingleNestedAttribute); ok {
					inner := slices.Sorted(maps.Keys(nested.Attributes))
					if !slices.Equal(inner, server.Attributes) {
						t.Errorf("%s: provider declares %v, simulator takes %v", field, inner, server.Attributes)
					}
				}
			}
		})
	}
	for name := range contract {
		if !seen[name] {
			t.Errorf("the simulator's %q kind has no resource", name)
		}
	}
}
