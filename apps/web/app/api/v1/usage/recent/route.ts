import { usagePath } from "@/lib/usage/proxy";
import { proxyLearningApi } from "@/lib/server/learning-api";

export const dynamic = "force-dynamic";

/** Same-origin read of recent requests and their cost (GET /api/v1/usage/recent). */
export async function GET(request: Request) {
  return proxyLearningApi(request, usagePath("/api/v1/usage/recent", request), {
    method: "GET",
  });
}
