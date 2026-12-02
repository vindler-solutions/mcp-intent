package mcpintent

import (
	"context"
	"math"
	"regexp"
	"slices"
	"strings"
)

// Router picks the guidance family for a stated task. An empty result means no family fits.
type Router interface {
	Route(ctx context.Context, task string, g *Guidance) (string, error)
}

// MaxFamilies is the most families one stated task is routed to.
const MaxFamilies = 3

// MultiRouter is a Router that can name several families, in the order the task asks for them.
// The entry tool uses RouteMany when the router has it.
type MultiRouter interface {
	Router
	RouteMany(ctx context.Context, task string, g *Guidance) ([]string, error)
}

// ParseFamilies returns the known family names in a model's comma-separated answer, first
// mention kept, at most MaxFamilies.
func ParseFamilies(answer string, g *Guidance) []string {
	picked := []string{}
	for _, part := range strings.Split(strings.ReplaceAll(strings.ToLower(answer), "\n", ","), ",") {
		name := strings.Trim(strings.TrimSpace(part), ".:'\"`")
		if g.Has(name) && !slices.Contains(picked, name) {
			picked = append(picked, name)
		}
	}
	if len(picked) > MaxFamilies {
		picked = picked[:MaxFamilies]
	}
	return picked
}

// RouterFunc adapts a function to Router.
type RouterFunc func(ctx context.Context, task string, g *Guidance) (string, error)

// Route calls f.
func (f RouterFunc) Route(ctx context.Context, task string, g *Guidance) (string, error) {
	return f(ctx, task, g)
}

var wordPattern = regexp.MustCompile(`[a-z0-9]+`)

// Same list as the Python package; the shared routing cases depend on it.
var stopwords = map[string]bool{
	"a": true, "an": true, "and": true, "are": true, "as": true, "at": true, "be": true, "by": true,
	"for": true, "from": true, "has": true, "have": true, "i": true, "in": true, "is": true,
	"it": true, "its": true, "of": true, "on": true, "or": true, "our": true, "please": true,
	"the": true, "their": true, "them": true, "they": true, "this": true, "to": true, "was": true,
	"we": true, "were": true, "with": true, "you": true, "your": true,
}

// keywordWeight: a configured keyword counts for more than a word shared with `when`.
const keywordWeight = 3

func words(text string) map[string]bool {
	out := map[string]bool{}
	for _, w := range wordPattern.FindAllString(strings.ToLower(text), -1) {
		if !stopwords[w] {
			out[w] = true
		}
	}
	return out
}

// KeywordRouter scores each family by its keywords (phrases found in the task) and by the words
// the task shares with the family's name and `when`, each weighted by how few families use it.
// Deterministic and free; give each family a few keywords.
type KeywordRouter struct{}

// Route implements Router.
func (KeywordRouter) Route(_ context.Context, task string, g *Guidance) (string, error) {
	text := strings.ToLower(task)
	taskWords := words(task)
	vocab := make([]map[string]bool, len(g.Families))
	count := map[string]int{}
	for i, f := range g.Families {
		vocab[i] = words(f.When)
		for w := range words(strings.ReplaceAll(f.Name, "_", " ")) {
			vocab[i][w] = true
		}
		for w := range vocab[i] {
			count[w]++
		}
	}
	n := float64(len(g.Families))
	best, bestScore := "", 0.0
	for i, f := range g.Families {
		score := 0.0
		for _, k := range f.Keywords {
			if strings.Contains(text, k) {
				score += keywordWeight
			}
		}
		for w := range taskWords {
			if vocab[i][w] {
				score += math.Log((n + 1) / float64(count[w]))
			}
		}
		if score > bestScore {
			best, bestScore = f.Name, score
		}
	}
	return best, nil
}
