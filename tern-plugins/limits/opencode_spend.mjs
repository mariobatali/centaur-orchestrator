// Spend on OpenCode's pay-as-you-go models as omp logged it on this PC, against the budget in the
// file given: { "budget": 30 }. It reads no key and calls no API.
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";

try {
	const { budget } = JSON.parse(readFileSync(process.argv[2], "utf8"));
	if (!(budget > 0)) throw new Error(`"budget" in ${process.argv[2]} must be a number above 0`);
	// stats.db only holds what omp has synced, and this syncs it. --json alone covers 24 hours.
	execFileSync("omp", ["stats", "--json"], { stdio: "ignore", timeout: 45_000, windowsHide: true });
	const db = new DatabaseSync(join(homedir(), ".omp", "stats.db"), { readOnly: true });
	const row = db.prepare("SELECT TOTAL(cost_total) AS spent FROM messages WHERE provider = 'opencode-zen'").get();
	console.log(JSON.stringify({ budget, spent: row.spent }));
} catch (e) {
	console.error(e.message);
	process.exit(1);
}
