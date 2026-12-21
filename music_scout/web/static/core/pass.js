/* What an action that asked the hunt loop for a pass tells the user.

   Every route that can ask for a pass answers pass_request: "queued",
   "failed" (the request could not be recorded), "not_needed", or "started"
   (the route ran the pass itself as the job it returns, whose drawer is the
   feedback, so the toast adds nothing about passes). */
import { toast } from "./toast.js";

// `done` says what the action did ("" when the pass is all it asked for) and
// shows in `kind`; `r` is the response, or the responses of a batch sent one
// request at a time, whose worst answer stands for the batch.
export function passToast(done, r, kind = "ok") {
  const pass = [r].flat().map((x) => x?.pass_request);
  if (pass.includes("failed")) toast([done, "No pass could be queued — see the logs"].filter(Boolean).join(". "), "warn", 6000);
  else if (pass.includes("queued")) toast([done, "A pass is queued"].filter(Boolean).join(". "), kind);
  else if (done) toast(done, kind);
}
