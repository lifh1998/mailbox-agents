export async function request(url, body) {
    const options = body ? {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
    } : {};
    const response = await fetch(url, options);
    if (!response.ok) {
        const problem = await response.json().catch(() => null);
        const detail = typeof problem?.detail === "string" ? problem.detail : "请求失败，请稍后重试。";
        throw Object.assign(new Error(detail), { status: response.status });
    }
    return response.json();
}
