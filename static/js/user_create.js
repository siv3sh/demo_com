document.addEventListener("DOMContentLoaded", function () {
  var sendTemp = document.getElementById("send_temp");
  var passwordGroup = document.getElementById("password-group");
  var passwordInput = document.getElementById("password");
  var confirmGroup = document.getElementById("confirm-password-group");
  var confirmInput = document.getElementById("confirm_password");

  if (!sendTemp || !passwordGroup || !passwordInput || !confirmGroup || !confirmInput) return;

  function toggle() {
    if (sendTemp.checked) {
      passwordGroup.style.display = "none";
      passwordInput.removeAttribute("required");
      confirmGroup.style.display = "none";
      confirmInput.removeAttribute("required");
    } else {
      passwordGroup.style.display = "block";
      passwordInput.setAttribute("required", "required");
      confirmGroup.style.display = "block";
      confirmInput.setAttribute("required", "required");
    }
  }

  sendTemp.addEventListener("change", toggle);
  toggle();
});

