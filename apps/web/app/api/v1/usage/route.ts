import { usagePath } from "@/lib/usage/proxy";
import { proxyLearningApi } from "@/lib/server/learning-api";

export const dynamic = "force-dynamic";

/** Same-origin read of the workspace usage summary (GET /api/v1/usage). */
export async function GET(request: Request) {
  return proxyLearningApi(request, usagePath("/api/v1/usage", request), { method: "GET" });
}
