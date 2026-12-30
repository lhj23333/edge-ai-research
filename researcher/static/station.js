document.addEventListener("DOMContentLoaded", () => {
  const visit = document.getElementById("reading-visit");
  if (visit) {
    fetch(visit.action, {method: "POST", body: new FormData(visit), credentials: "same-origin"})
      .then((response) => {
        if (!response.ok) throw new Error("阅读进度保存失败");
      }).catch(() => {
        const notice = document.createElement("p");
        notice.setAttribute("role", "status");
        notice.className = "alert tone-warning";
        notice.textContent = "本次阅读进度未能保存，补读入口将继续保留。";
        visit.insertAdjacentElement("beforebegin", notice);
      });
  }

  const targetKind = document.getElementById("question-target-kind");
  if (targetKind) {
    const target = targetKind.form.elements.target_id;
    const updateTargets = () => {
      for (const option of target.options) {
        if (option.value) option.hidden = option.dataset.kind !== targetKind.value;
      }
      if (target.selectedOptions[0]?.hidden) target.value = "";
    };
    targetKind.addEventListener("change", updateTargets);
    updateTargets();
  }
});
