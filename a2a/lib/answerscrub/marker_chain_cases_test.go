package answerscrub

import (
	"strings"
	"testing"
)

// Runs glued onto a marker, after a "]": a token-shaped run after a run
// that is not one is still taken, and a run that ends in a key glued onto
// its separator takes the key's value with it, giving none of the run's
// bytes back. Every value is synthetic.
func TestGluedRunsAfterAMarker(t *testing.T) {
	for _, c := range []struct {
		name, in string
		gone     []string
		kept     []string
	}{
		{"case 1: a token after a short run", "token=[redacted]]short]Gh56Ij78Kl", []string{"Gh56Ij78Kl"}, []string{"token="}},
		{"case 2: an arrow pair glued onto a run", "password: [redacted]]ZqRBI1oOZS7xtoken-> ZqHCoHPbzR7x", []string{"ZqHCoHPbzR7x", "ZqRBI1oOZS7x", "token"}, []string{"password: "}},
		{"case 3: no token in the chain", "a=[redacted]]word]other and more", nil, []string{"word]other and more"}},
		{"case 10: an escaped quote pair before a glued key stays one value", `password: \"hunter2" [redacted]]Su9Qv6L6Zstoken: \"x"`, []string{"hunter2"}, nil},
		{"case 11: a quote after a glued key may close an earlier value", "password: 'hunter2 ghp_Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56Qr78]Su9Qv6L6Zstoken: 'x' rest", []string{"hunter2"}, nil},
		{"case 12: a JSON string ending in a blank stays JSON", `{"a":"[redacted]]Ab12Cd34Eftoken: ","b":"ok"}`, nil, []string{`","b":"ok"}`}},
		{"case 13: an unclosed quote after a glued key takes nothing more", "x: [redacted]]Ab12Cd34Eftoken: \"unclosed\nThe deploy finished.", nil, []string{"The deploy finished."}},
		{"case 14: a value followed by a pair joined with a comma", "x: [redacted]]Ab12Cd34Eftoken: Hc6Yt1Wq9Ze3,user=bob", []string{"Hc6Yt1Wq9Ze3"}, []string{"user=bob"}},
		{"case 15: a value followed by a pair joined with a semicolon", "x: [redacted]]Ab12Cd34Eftoken: Hc6Yt1Wq9Ze3;user=bob", []string{"Hc6Yt1Wq9Ze3"}, []string{"user=bob"}},
		{"case 16: a value followed by a pair joined with an ampersand", "x: [redacted]]Ab12Cd34Eftoken=Hc6Yt1Wq9Ze3&user=bob", []string{"Hc6Yt1Wq9Ze3"}, []string{"user=bob"}},
		{"case 17: a value that holds joiners is taken whole", "x: [redacted]]Ab12Cd34Eftoken: Ab1Xq7,cD2Wr8;eF3Ys9&gH4Zt0 rest", []string{"Ab1Xq7", "cD2Wr8", "eF3Ys9", "gH4Zt0"}, []string{" rest"}},
		{"case 18: a value before a joiner and a quote is still taken", "x: [redacted]]Ab12Cd34Eftoken: Hc6Yt1Wq9Ze3,'quoted' rest", []string{"Hc6Yt1Wq9Ze3"}, []string{"'quoted' rest"}},
		{"case 19: a value before a joiner and a backslash is still taken", `x: [redacted]]Ab12Cd34Eftoken: Hc6Yt1Wq9Ze3;ab\cd rest`, []string{"Hc6Yt1Wq9Ze3"}, nil},
		{"case 4: a quoted key after a glued key is not taken as its value", `password: [redacted]]ZqRBI1oOZS7xtoken: "password": "Zq9Xw8Vu7Ts6Rq5P"`, []string{"Zq9Xw8Vu7Ts6Rq5P", "ZqRBI1oOZS7x"}, []string{`"password"`}},
		{"case 5: the next pair after a glued key keeps its key", "x: [redacted]]Ab12Cd34Eftoken: secret= Zq9Xw8Vu7Ts6Rq5P", []string{"Zq9Xw8Vu7Ts6Rq5P"}, []string{"secret"}},
		{"case 6: only one token after a glued key", "x: [redacted]]Ab12Cd34Eftoken= Hc6Yt1Wq9Ze3 see the doc for details", []string{"Hc6Yt1Wq9Ze3"}, []string{"see the doc for details"}},
		{"case 7: a JSON string's closing quote is not a value", `{"a":"[redacted]]Ab12Cd34Eftoken:","b":"ok"}`, nil, []string{`","b":"ok"}`}},
		{"case 8: a header after a glued key is left for its rule", "Authorization:5aCJ0rqTxCAKIALMKYMLZ6UY8Edfu5vu4D uV2Xho3b]6Ppasswd:Authorization:", []string{"5aCJ0rqTxC"}, []string{"Authorization:"}},
		{"case 9: the next pair's quoted key after a glued key", `x: ghp_Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56Qr78]Ab12Cd34Eftoken: "password": "Zq9Xw8Vu7Ts6Rq5Pghp_Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56Qr78]Gh56Ij78Kl"`, []string{"Zq9Xw8Vu7Ts6Rq5P"}, nil},
	} {
		t.Run(c.name, func(t *testing.T) {
			got := executorScrub(c.in)
			for _, g := range c.gone {
				if strings.Contains(got, g) {
					t.Errorf("%q stayed visible: %q", g, got)
				}
			}
			for _, k := range c.kept {
				if !strings.Contains(got, k) {
					t.Errorf("%q was taken: %q", k, got)
				}
			}
			if g := gatewayScrub(got); g != got {
				t.Errorf("the gateway's pass changed it: %q -> %q", got, g)
			}
		})
	}
}
