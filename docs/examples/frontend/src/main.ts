import { onRocks, type Observation } from "./log.js";

const sightings: Observation[] = [
  { name: "Limpet", habitat: "rock" },
  { name: "Sand dollar", habitat: "sand" },
  { name: "Barnacle", habitat: "rock" },
];
const filter = document.querySelector("button");
const list = document.querySelector("ul");
const status = document.querySelector("output");
if (filter && list && status) {
  const render = (rocks: boolean) => {
    const entries = rocks ? onRocks(sightings) : sightings;
    filter.setAttribute("aria-pressed", String(rocks));
    list.replaceChildren(
      ...entries.map(({ name, habitat }) => {
        const item = document.createElement("li");
        item.textContent = name;
        const label = document.createElement("span");
        label.textContent = habitat;
        item.append(label);
        return item;
      }),
    );
    status.textContent = entries.length + " sightings" + (rocks ? " on rock" : "");
  };
  filter.addEventListener("click", () => render(filter.getAttribute("aria-pressed") !== "true"));
  render(false);
  filter.disabled = false;
}
