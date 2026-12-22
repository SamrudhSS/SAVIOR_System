import { afterEach, describe, expect, it, vi } from "vitest"
import { apiFetch, clearOperatorToken, getOperatorRole, getOperatorToken, setOperatorRole, setOperatorToken } from "@/lib/api"

afterEach(() => { clearOperatorToken(); vi.unstubAllGlobals() })
describe("operator session capabilities", () => {
  it("defaults to read-only and preserves the verified role", () => {
    expect(getOperatorRole()).toBe("viewer")
    setOperatorRole("dispatcher")
    expect(getOperatorRole()).toBe("dispatcher")
    setOperatorRole("unexpected")
    expect(getOperatorRole()).toBe("viewer")
  })
  it("clears rejected credentials and signals expiry on a 401", async () => {
    setOperatorToken("test-token")
    setOperatorRole("admin")
    const expired = vi.fn()
    window.addEventListener("savior:session-expired", expired)
    const http = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => ({ status: 401 }) as Response)
    vi.stubGlobal("fetch", http)
    await apiFetch("/api/emergencies/recent")
    expect(new Headers(http.mock.calls[0]?.[1]?.headers).get("Authorization")).toBe("Bearer test-token")
    expect(getOperatorToken()).toBeNull()
    expect(getOperatorRole()).toBe("viewer")
    expect(expired).toHaveBeenCalledOnce()
    window.removeEventListener("savior:session-expired", expired)
  })
})
