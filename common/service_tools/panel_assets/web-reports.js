"use strict";
// Render only selected fields from local CLI output. Never navigate to report URLs.
(() => {
    const input = document.querySelector("#report-files");
    const clear = document.querySelector("#report-clear");
    const status = document.querySelector("#report-status");
    const results = document.querySelector("#report-results");
    if (!(input instanceof HTMLInputElement) ||
        !(clear instanceof HTMLButtonElement) ||
        !(status instanceof HTMLElement) ||
        !(results instanceof HTMLElement))
        return;
    function object(value) {
        if (!value || typeof value !== "object" || Array.isArray(value))
            throw Error();
        return value;
    }
    function records(value, maximum = 50) {
        if (!Array.isArray(value) || value.length > maximum)
            throw Error();
        return value.map(object);
    }
    function label(value) {
        if (typeof value !== "string" || !value.trim())
            throw Error();
        return value.slice(0, 256);
    }
    function number(value) {
        if (typeof value !== "number" || !Number.isFinite(value))
            throw Error();
        return value;
    }
    function count(value) {
        const amount = number(value);
        if (!Number.isSafeInteger(amount) || amount < 0)
            throw Error();
        return amount;
    }
    function add(parent, tag, text = "", style = "") {
        const item = document.createElement(tag);
        item.className = style;
        item.textContent = text;
        parent.append(item);
        return item;
    }
    function format(value, unit, signed = false) {
        const sign = signed && value > 0 ? "+" : "";
        return sign + value.toLocaleString("en-US") + unit;
    }
    function delta(parent, change, unit) {
        const value = number(change);
        add(parent, "span", value === 0 ? "Unchanged" : format(value, unit, true), value > 0 ? "review" : value < 0 ? "pass" : "endpoint");
    }
    const metrics = {
        transfer_bytes: ["Transferred", " B"],
        requests: ["Requests", ""],
        ready_ms: ["Ready", " ms"],
        interaction_ms: ["Interaction", " ms"],
        first_paint_ms: ["First paint", " ms"],
        largest_paint_ms: ["Largest paint", " ms"],
        layout_shift: ["Layout shift", ""],
    };
    function performanceReport(body, data) {
        const visits = object(data.visits);
        const baseline = data.changes !== undefined;
        const changes = baseline ? object(data.changes) : {};
        const before = data.baseline_build ? label(data.baseline_build) : "baseline";
        const after = data.build ? label(data.build) : "current build";
        let review = false;
        add(body, "p", (baseline ? before + " → " : "") +
            after +
            " · " +
            count(data.runs) +
            (data.runs === 1 ? " run per visit" : " runs per visit"));
        if (baseline && data.comparable !== true) {
            add(body, "p", "No comparable visits. Check browser versions and run counts.", "review");
            review = true;
        }
        else if (baseline) {
            add(body, "p", "Signed changes compare matching visits. Missing values have no delta.", "endpoint");
        }
        if (data.budget !== undefined) {
            const budget = object(data.budget);
            const exceeded = records(budget.exceeded);
            const gate = budget.enforced === true ? "Enforced" : "Advisory";
            if (budget.complete !== true) {
                add(body, "p", gate + " budget incomplete. Repeat all matching visits.", "review");
                review = true;
            }
            else if (!exceeded.length) {
                add(body, "p", gate + " budget met.", "pass");
            }
            for (const item of exceeded) {
                const key = label(item.metric);
                if (key !== "requests" && key !== "transfer_bytes")
                    throw Error();
                const [name, unit] = metrics[key];
                add(body, "p", gate +
                    " limit exceeded · " +
                    label(item.screen) +
                    " " +
                    label(item.visit) +
                    " · " +
                    name +
                    " " +
                    format(number(item.increase), unit, true) +
                    " (limit " +
                    format(count(item.limit), unit, true) +
                    ")", "review");
                review = true;
            }
        }
        const grid = add(body, "div", "", "readings");
        for (const screen of ["phone", "desktop"]) {
            if (!(screen in visits))
                continue;
            const pair = object(visits[screen]);
            for (const visit of ["first", "repeat"]) {
                const row = object(pair[visit]);
                const diff = baseline ? object(object(changes[screen])[visit]) : {};
                const card = add(grid, "div");
                add(card, "h4", screen + " · " + visit);
                const fields = add(card, "dl");
                for (const [key, [name, unit]] of Object.entries(metrics)) {
                    if (row[key] == null && key !== "transfer_bytes" && key !== "requests")
                        continue;
                    add(fields, "dt", name);
                    const field = add(fields, "dd", format(number(row[key]), unit));
                    if (key in diff && data.comparable === true)
                        delta(field, object(diff[key]).change, unit);
                }
            }
        }
        if (!grid.childElementCount)
            throw Error();
        for (const issue of Object.keys(object(data.errors)).slice(0, 12)) {
            add(body, "p", label(issue).replaceAll("_", " "), "fail");
            review = true;
        }
        return review;
    }
    function pageReport(body, data) {
        const runs = records(data.runs, 12);
        if (!runs.length)
            throw Error();
        if (data.build)
            add(body, "p", label(data.build));
        const list = add(body, "ul");
        for (const row of runs) {
            const findings = records(row.findings);
            const ok = findings.length === 0;
            if (row.ok !== ok || (ok && !count(row.checks)))
                throw Error();
            const item = add(list, "li", label(row.name) +
                " · " +
                count(row.width) +
                " px · " +
                count(row.steps_completed) +
                (row.steps_completed === 1 ? " step · " : " steps · "));
            add(item, "strong", ok ? "Passed" : "Failed", ok ? "pass" : "fail");
            for (const finding of findings) {
                const detail = finding.issue === "horizontal_overflow"
                    ? " (" + count(row.overflow_px) + " px)"
                    : count(finding.count) > 1
                        ? " × " + count(finding.count)
                        : "";
                add(item, "div", (finding.step === 0 ? "On load" : "Step " + count(finding.step)) +
                    " · " +
                    label(finding.issue).replaceAll("_", " ") +
                    detail);
            }
        }
        return runs.some((row) => !row.ok);
    }
    function releaseReport(body, data) {
        if (typeof data.coverage_complete !== "boolean")
            throw Error();
        if ("files" in data) {
            const info = add(body, "p", count(data.files) + " files · " + format(count(data.total_bytes), " B"));
            if (data.comparison) {
                add(info, "span", " · ");
                delta(info, object(data.comparison).change_bytes, " B");
            }
        }
        else {
            const pages = records(data.pages);
            if (!pages.length)
                throw Error();
            add(body, "p", "Delivery checked on " + pages.length + (pages.length === 1 ? " page" : " pages"));
        }
        if (!data.coverage_complete)
            add(body, "p", "Coverage incomplete. Review skipped assets.", "review");
        const findings = records(data.findings);
        for (const finding of findings) {
            const row = add(body, "p");
            add(row, "strong", label(finding.issue).replaceAll("_", " ") + " · ", finding.severity === "warning" ? "review" : "fail");
            add(row, "span", label(finding.remediation));
        }
        if (data.output_truncated)
            add(body, "p", "Additional findings omitted.", "review");
        return findings.length > 0 || !data.coverage_complete || data.ok !== true;
    }
    function render(box, data) {
        if (data.schema_version !== 1 || typeof data.ok !== "boolean")
            throw Error();
        const heading = add(box, "div", "", "report-heading");
        const title = add(heading, "h3");
        let review;
        if ("step_results" in data) {
            title.textContent = "Project CI";
            const steps = records(data.step_results, 128);
            if (!steps.length || count(data.completed_steps) > steps.length)
                throw Error();
            const list = add(box, "ul");
            for (const step of steps) {
                add(list, "li", label(step.stage) +
                    " " +
                    count(step.step) +
                    " · " +
                    label(step.status) +
                    " · " +
                    format(count(step.elapsed_ms), " ms"));
            }
            review =
                steps.some((step) => step.status !== "passed") || data.completed_steps !== steps.length;
        }
        else if (data.kind === "page_check") {
            title.textContent = "Browser checks";
            review = pageReport(box, data);
        }
        else if (data.measurement_version === 3) {
            title.textContent = "Page performance";
            review = performanceReport(box, data);
        }
        else if ("stage" in data && "build" in data) {
            title.textContent = "Release rehearsal";
            review = releaseReport(box, object(data.build));
            if ("delivery" in data)
                review = releaseReport(box, object(data.delivery)) || review;
            else if (data.ok)
                throw Error();
        }
        else {
            title.textContent = "files" in data ? "Build output" : "Site delivery";
            review = releaseReport(box, data);
        }
        if (!data.ok && data.issue)
            add(box, "p", label(data.issue).replaceAll("_", " "), "fail");
        add(heading, "strong", !data.ok ? "Failed" : review ? "Review" : "Passed", !data.ok ? "fail" : review ? "review" : "pass");
        return !data.ok || review;
    }
    let generation = 0;
    input.disabled = false;
    input.addEventListener("change", async () => {
        const files = input.files;
        if (!files?.length)
            return;
        const current = ++generation;
        clear.disabled = false;
        results.replaceChildren();
        if (files.length > 8) {
            status.textContent = "Choose up to eight files at once.";
            input.value = "";
            return;
        }
        const selected = Array.from(files);
        input.value = "";
        status.textContent = "Reading reports…";
        let attention = 0;
        for (const file of selected) {
            const box = document.createElement("section");
            box.className = "report-box";
            try {
                if (file.size > 1048576)
                    throw Error();
                const data = JSON.parse(await file.text());
                if (current !== generation)
                    return;
                if (render(box, object(data)))
                    attention++;
            }
            catch {
                if (current !== generation)
                    return;
                box.replaceChildren();
                add(box, "h3", "Cannot open report", "fail");
                add(box, "p", file.size > 1048576
                    ? "File exceeds 1 MiB."
                    : "Choose a supported Basaltwater JSON report.");
                attention++;
            }
            const filename = document.createElement("small");
            filename.textContent = file.name;
            box.prepend(filename);
            results.append(box);
        }
        status.textContent =
            selected.length +
                (selected.length === 1 ? " file" : " files") +
                " · " +
                (attention ? attention + " to review" : "All checks passed");
    });
    clear.addEventListener("click", () => {
        generation++;
        results.replaceChildren();
        input.value = "";
        status.textContent = "No reports open";
        clear.disabled = true;
        input.focus();
    });
})();
