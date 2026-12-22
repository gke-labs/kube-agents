/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package alertwebhook

import (
	"encoding/json"
	"fmt"
)

// maxDecodeErrorRunes is the limit of the part of an error text that comes
// from the JSON decoder.
const maxDecodeErrorRunes = 200

// decodeNotice reads body, one JSON object, into notice. format names the
// format in the error text. The error of the JSON decoder can hold text of
// the notice (the key of a label, a number as the notice wrote it), so the
// error text holds it cleaned and cut, as each text of a record.
func decodeNotice(body []byte, notice any, format string) error {
	if err := json.Unmarshal(body, notice); err != nil {
		detail, _ := cutText(clean(err.Error()), maxDecodeErrorRunes)
		return fmt.Errorf("the notice is no JSON object of %s: %s", format, detail)
	}
	return nil
}
