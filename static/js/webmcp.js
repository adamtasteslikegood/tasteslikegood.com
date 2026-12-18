(() => {
    const navigatorContext = navigator.modelContext;
    const context = typeof navigatorContext?.registerTool === "function"
        ? navigatorContext
        : document.modelContext;
    if (typeof context?.registerTool !== "function") return;
    const registered = Symbol.for("tasteslikegood.webmcp.started");
    if (globalThis[registered]) return;
    globalThis[registered] = true;

    const catalogUrl = "/api/agent/tools";
    const publicRequest = { credentials: "omit", redirect: "error" };
    const isObject = (value) => typeof value === "object" && value !== null && !Array.isArray(value);

    function readArguments(name, input) {
        if (!isObject(input)) throw new Error("Recipe tool arguments must be an object.");

        if (name === "get_recipe") {
            const { slug } = input;
            if (typeof slug !== "string" || !slug || slug.length > 510 || [...slug].length > 255) {
                throw new Error("Expected a recipe slug of 1 to 255 characters.");
            }
            return { slug };
        }

        const { query = "", limit } = input;
        if (typeof query !== "string") throw new Error("Expected a search query string.");
        const words = query.trim();
        if (words.length > 200 || [...words].length > 100) {
            throw new Error("Search queries must be at most 100 characters.");
        }
        if (limit !== undefined && (!Number.isInteger(limit) || limit < 1 || limit > 20)) {
            throw new Error("Search limit must be an integer from 1 to 20.");
        }
        return { query: words, limit };
    }

    async function discoverTools() {
        const response = await fetch(catalogUrl, publicRequest);
        if (!response.ok) return;
        const catalog = await response.json();
        if (!isObject(catalog) || !Array.isArray(catalog.tools)) return;

        const register = async (name) => {
            const definition = catalog.tools.find(
                (tool) => isObject(tool) && tool.name === name && tool.requiresSignIn === false,
            );
            if (!definition) return;
            const { description, inputSchema } = definition;
            if (typeof description !== "string" || !isObject(inputSchema) || inputSchema.type !== "object") {
                return;
            }

            await context.registerTool({
                name,
                description,
                inputSchema,
                annotations: { readOnlyHint: true, untrustedContentHint: true },
                async execute(input) {
                    const result = await fetch(`${catalogUrl}/${name}`, {
                        ...publicRequest,
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(readArguments(name, input)),
                    });
                    if (!result.ok) throw new Error(`Recipe tool request failed (${result.status}).`);
                    return { content: [{ type: "text", text: JSON.stringify(await result.json()) }] };
                },
            });
        };
        await Promise.allSettled(["search_recipes", "get_recipe"].map(register));
    }

    void discoverTools().catch(() => undefined);
})();
