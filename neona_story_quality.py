"""Free, conservative screening of captions before Story preparation."""
import re


_DIRECT_RESPONSE = (
    r"(?:записывайтесь|записаться можно|для записи пишите|пишите|напишите|"
    r"заказывайте|покупайте|для заказа пишите) "
    r"(?:мне )?(?:в личку|в личные сообщения|в директ|в direct|в лс)"
)
_PROMOTIONAL_CAPTION = re.compile(
    r"(?:(?:можно пройти|приглашаю на|приглашаем на|приходите на) "
    r"(?:тест[ -]+драйв|пробную процедуру|бесплатную консультацию)[.,! ]+)?"
    + _DIRECT_RESPONSE
    + r"[.!… ]*",
    re.IGNORECASE,
)


def is_ad_only_caption(caption):
    """Skip a bare sales instruction without guessing what unseen media contains."""
    caption = re.sub(r"https?://\S+|[@#]\w+", " ", str(caption or ""))
    return bool(_PROMOTIONAL_CAPTION.fullmatch(" ".join(caption.split())))
