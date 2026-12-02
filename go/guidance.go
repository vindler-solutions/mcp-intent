// Package mcpintent adds an intent-first entry tool to MCP servers built with the official Go
// SDK (github.com/modelcontextprotocol/go-sdk). The agent's first call states the task in one
// sentence; the tool answers with the steps and rules for that kind of task, and an optional
// handle. The behaviour follows docs/spec.md in the mcp-intent repository.
package mcpintent

import (
	"errors"
	"fmt"
	"os"
	"slices"
	"strings"

	"gopkg.in/yaml.v3"
)

// DefaultFallback is returned when the guidance file sets no fallback.
const DefaultFallback = "Read the relevant records before changing anything, make the change " +
	"with the matching tool, and confirm the result before you finish."

const rulesHeading = "Rules that apply:"

// ErrGuidance marks a malformed guidance file or value.
var ErrGuidance = errors.New("mcpintent: invalid guidance")

func guidanceErr(format string, args ...any) error {
	return fmt.Errorf("%w: %s", ErrGuidance, fmt.Sprintf(format, args...))
}

// Family is one kind of task, with the steps returned for it.
type Family struct {
	Name     string
	When     string
	Steps    string
	Keywords []string
}

// Rule is returned with every family it is tagged for.
type Rule struct {
	Text     string
	Families []string
}

// Guidance is what the entry tool hands out. Families keep their file order, which breaks
// routing ties.
type Guidance struct {
	Families []Family
	Rules    []Rule
	Fallback string
	byName   map[string]int
	byFamily map[string][]string
}

// NewGuidance validates and indexes guidance built in code.
func NewGuidance(families []Family, rules []Rule, fallback string) (*Guidance, error) {
	if len(families) == 0 {
		return nil, guidanceErr("guidance needs at least one family")
	}
	if fallback == "" {
		fallback = DefaultFallback
	}
	g := &Guidance{Families: families, Rules: rules, Fallback: fallback,
		byName: map[string]int{}, byFamily: map[string][]string{}}
	for i, f := range families {
		if f.When == "" || f.Steps == "" {
			return nil, guidanceErr("family %q needs 'when' and 'steps'", f.Name)
		}
		g.byName[f.Name] = i
	}
	for _, r := range rules {
		if r.Text == "" || len(r.Families) == 0 {
			return nil, guidanceErr("each rule needs 'text' and 'families': %q", r.Text)
		}
		var unknown []string
		for _, name := range r.Families {
			if _, ok := g.byName[name]; !ok {
				unknown = append(unknown, name)
			}
		}
		if len(unknown) > 0 {
			return nil, guidanceErr("rule tagged with unknown families %v: %q", unknown, r.Text)
		}
	}
	for _, f := range families {
		for _, r := range rules {
			for _, name := range r.Families {
				if name == f.Name {
					g.byFamily[f.Name] = append(g.byFamily[f.Name], r.Text)
				}
			}
		}
	}
	return g, nil
}

// Has reports whether a family exists.
func (g *Guidance) Has(name string) bool {
	_, ok := g.byName[name]
	return ok
}

// TextFor is the answer the entry tool returns for a family; an empty name gives the fallback.
// TextForMany is the answer for several families in order: each family's steps under its name,
// then every rule tagged with any of them, once, in file order. One name is TextFor; none is
// the fallback.
func (g *Guidance) TextForMany(names []string) string {
	switch len(names) {
	case 0:
		return strings.TrimSpace(g.Fallback)
	case 1:
		return g.TextFor(names[0])
	}
	blocks := make([]string, 0, len(names))
	for _, n := range names {
		blocks = append(blocks, n+":\n"+strings.TrimSpace(g.Families[g.byName[n]].Steps))
	}
	text := strings.Join(blocks, "\n\n")
	lines := []string{}
	for _, r := range g.Rules {
		for _, f := range r.Families {
			if slices.Contains(names, f) {
				lines = append(lines, "- "+r.Text)
				break
			}
		}
	}
	if len(lines) == 0 {
		return text
	}
	return text + "\n\n" + rulesHeading + "\n" + strings.Join(lines, "\n")
}

func (g *Guidance) TextFor(family string) string {
	i, ok := g.byName[family]
	if family == "" || !ok {
		return strings.TrimSpace(g.Fallback)
	}
	steps := strings.TrimSpace(g.Families[i].Steps)
	rules := g.byFamily[family]
	if len(rules) == 0 {
		return steps
	}
	lines := make([]string, len(rules))
	for j, r := range rules {
		lines[j] = "- " + r
	}
	return steps + "\n\n" + rulesHeading + "\n" + strings.Join(lines, "\n")
}

// LoadGuidance reads a guidance YAML file.
func LoadGuidance(path string) (*Guidance, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("mcpintent: reading guidance: %w", err)
	}
	return ParseGuidance(data)
}

// ParseGuidance parses guidance from YAML (or JSON, which YAML accepts).
func ParseGuidance(data []byte) (*Guidance, error) {
	var doc yaml.Node
	if err := yaml.Unmarshal(data, &doc); err != nil {
		return nil, guidanceErr("%v", err)
	}
	if len(doc.Content) == 0 || doc.Content[0].Kind != yaml.MappingNode {
		return nil, guidanceErr("expected a mapping at the top level")
	}
	top := doc.Content[0]
	familiesNode := child(top, "families")
	if familiesNode == nil || familiesNode.Kind != yaml.MappingNode || len(familiesNode.Content) == 0 {
		return nil, guidanceErr("'families' must be a non-empty mapping")
	}
	var families []Family
	for i := 0; i+1 < len(familiesNode.Content); i += 2 {
		name, spec := familiesNode.Content[i].Value, familiesNode.Content[i+1]
		if spec.Kind != yaml.MappingNode {
			return nil, guidanceErr("family %q needs 'when' and 'steps'", name)
		}
		f := Family{Name: name, When: scalar(child(spec, "when")), Steps: scalar(child(spec, "steps"))}
		for _, k := range sequence(child(spec, "keywords")) {
			f.Keywords = append(f.Keywords, strings.ToLower(k))
		}
		families = append(families, f)
	}
	var rules []Rule
	if rulesNode := child(top, "rules"); rulesNode != nil && rulesNode.Kind == yaml.SequenceNode {
		for _, item := range rulesNode.Content {
			if item.Kind != yaml.MappingNode {
				return nil, guidanceErr("each rule needs 'text' and 'families'")
			}
			rules = append(rules, Rule{Text: scalar(child(item, "text")), Families: sequence(child(item, "families"))})
		}
	}
	return NewGuidance(families, rules, scalar(child(top, "fallback")))
}

func child(m *yaml.Node, key string) *yaml.Node {
	if m == nil || m.Kind != yaml.MappingNode {
		return nil
	}
	for i := 0; i+1 < len(m.Content); i += 2 {
		if m.Content[i].Value == key {
			return m.Content[i+1]
		}
	}
	return nil
}

func scalar(n *yaml.Node) string {
	if n == nil || n.Kind != yaml.ScalarNode || n.Tag == "!!null" {
		return ""
	}
	return n.Value
}

func sequence(n *yaml.Node) []string {
	if n == nil || n.Kind != yaml.SequenceNode {
		return nil
	}
	out := make([]string, 0, len(n.Content))
	for _, item := range n.Content {
		out = append(out, scalar(item))
	}
	return out
}
