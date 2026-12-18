"""Private editor for the authenticated Agency W profile."""
from __future__ import annotations
import base64, io, re, uuid, html
from datetime import datetime, timezone
from typing import Any, Callable
import requests
import streamlit as st
from PIL import Image, ImageOps
from journal_card_common import BUCKET, TYPES, signed_url

def crop(raw: bytes, x: int, y: int, zoom: int) -> str:
    if len(raw)>8*1024**2:
        raise ValueError("Фото должно быть до 8 МБ.")
    with Image.open(io.BytesIO(raw)) as im:
        if im.format not in ("JPEG","PNG","WEBP") or im.width*im.height>24000000:
            raise ValueError("Выберите JPG, PNG или WebP до 24 мегапикселей.")
        im = ImageOps.exif_transpose(im).convert("RGB")
        w = min(im.width, im.height*.8)*100/zoom
        h = w*1.25
        left, top = (im.width-w)*x/100,(im.height-h)*y/100
        im = im.resize((480,600),Image.Resampling.LANCZOS,box=(left,top,min(im.width,left+w),min(im.height,top+h)))
        for quality in (87,72,55,40):
            buf=io.BytesIO()
            im.save(buf,"JPEG",quality=quality,optimize=True)
            if buf.tell()<=132000:
                return base64.b64encode(buf.getvalue()).decode("ascii")
    raise ValueError("Выберите менее детализированный снимок.")

def media_type(name: str, raw: bytes) -> str:
    ext=name.lower().split(".")[-1]
    if not 128<=len(raw)<=30*1024**2:
        raise ValueError("Нужна запись до 30 МБ.")
    ok={"mp3":raw.startswith((b"ID3",b"\xff\xfb",b"\xff\xf3",b"\xff\xf2")),
        "wav":raw.startswith(b"RIFF") and raw[8:12]==b"WAVE",
        "ogg":raw.startswith(b"OggS"), "webm":raw.startswith(b"\x1aE\xdf\xa3"),
        "mp4":raw[4:8]==b"ftyp","m4a":raw[4:8]==b"ftyp"}
    if not ok.get(ext):
        raise ValueError("Не удалось распознать формат записи. Выберите другой файл.")
    return ext

class Store:
    def __init__(self, owner: int, secret: Callable[[str],str]) -> None:
        self.owner=int(owner)
        self.url=secret("SUPABASE_URL").rstrip("/")
        self.key=secret("SUPABASE_SECRET_KEY")
        self.table="/rest/v1/journal_partner_cards"
        self.filters={"owner_id":"eq."+str(self.owner)}

    def call(self, method: str, path: str, headers: dict | None=None, **kw: Any) -> requests.Response:
        head={"apikey":self.key,"Authorization":"Bearer "+self.key,**(headers or {})}
        r=requests.request(method,self.url+path,headers=head,timeout=(6,55),**kw)
        r.raise_for_status()
        return r

    def load(self) -> dict:
        return next(iter(self.call("GET",self.table,params=self.filters).json()),{})

    def upload(self, raw: bytes, ext: str) -> str:
        # The bucket is provisioned only on the first recording.
        endpoint="/storage/v1/bucket/"+BUCKET
        try:
            bucket=self.call("GET",endpoint).json()
        except requests.HTTPError as ex:
            if ex.response.status_code not in (400,404):
                raise
            self.call("POST","/storage/v1/bucket",json={"id":BUCKET,"name":BUCKET,"public":False,
                "file_size_limit":31457280,"allowed_mime_types":list(TYPES.values())})
            bucket=self.call("GET",endpoint).json()
        if bucket.get("public") is not False:
            raise RuntimeError("bucket")
        path=uuid.uuid4().hex+"."+ext
        self.call("POST","/storage/v1/object/"+BUCKET+"/"+path,
                  headers={"Content-Type":TYPES[ext]},data=raw)
        return path

    def remove_media(self, path: str) -> None:
        if not path:
            return
        try:
            self.call("DELETE","/storage/v1/object/"+BUCKET,json={"prefixes":[path]})
        except requests.RequestException:
            st.session_state["journal_warning_"+str(self.owner)]="Старая запись скрыта. Удаление файла из хранилища не подтверждено."

    def save(self, data: dict, old: dict) -> None:
        data={**data,"owner_id":self.owner,"updated_at":datetime.now(timezone.utc).isoformat()}
        # A stale tab must never overwrite a later withdrawal of consent.
        if old:
            response=self.call("PATCH",self.table,params={**self.filters,"updated_at":"eq."+old["updated_at"]},
                headers={"Prefer":"return=representation"},json=data)
        else:
            response=self.call("POST",self.table,headers={"Prefer":"return=representation"},json=data)
        if not response.json():
            raise RuntimeError("changed")
        # Also preserve older videos moved between columns.
        previous={old.get(k) for k in ("recording","video_path")}
        current={data.get(k,old.get(k)) for k in ("recording","video_path")}
        for path in previous-current:
            if path:
                self.remove_media(path)

def render_card(owner: int, name: str, link: str, secret: Callable[[str],str], section: str="photo") -> None:
    st.markdown("#### Моя визитка в журнале")
    st.caption("Покажите читателю, с кем он встретится. Текст и фото можно подготовить без публикации.")
    try:
        db=Store(owner,secret)
        old=db.load()
        ns="wj_"+str(owner)+"_"+str(old.get("updated_at","new"))+"_"
        def done(message: str) -> None:
            st.session_state["wj_done_"+str(owner)]=message
            st.rerun()
        for key,fn in [("wj_done_",st.success),("journal_warning_",st.warning)]:
            if key+str(owner) in st.session_state:
                fn(st.session_state.pop(key+str(owner)))
        live=bool(old.get("published"))
        st.write("🟢 Визитка опубликована" if live else "Визитка не опубликована")
        st.link_button("Открыть мой журнал ↗",link)
        if live and st.button("Снять с публикации",key=ns+"hide"):
            db.save({"published":False,"consent_at":None,"consent_version":None},old)
            done("Визитка снята с публикации. Черновик сохранён.")
        if old and st.checkbox("Хочу удалить визитку и записи",key=ns+"remove"):
            if st.button("Удалить без восстановления",key=ns+"delete"):
                deleted=db.call("DELETE",db.table,params={**db.filters,"updated_at":"eq."+old["updated_at"]},
                                headers={"Prefer":"return=representation"}).json()
                if not deleted:
                    raise RuntimeError("changed")
                db.remove_media(old.get("recording",""))
                db.remove_media(old.get("video_path",""))
                done("Визитка удалена. Партнёрская ссылка продолжает работать.")
        def field(label: str,k: str,n: int,default: str="") -> str:
            return st.text_input(label,value=old.get(k,default),max_chars=n,key=ns+k).strip()
        # Put the requested control first without hiding or resetting the others.
        pic=old.get("portrait","")
        previous=old.get("recording","")
        legacy_movie=previous.endswith((".webm",".mp4"))
        paths={"audio":"" if legacy_movie else previous,
               "video":old.get("video_path") or (previous if legacy_movie else "")}
        uploads: dict[str,tuple[bytes,str]]={}
        fields=["photo","story","audio","video"]
        if section in fields:
            fields.remove(section)
            fields.insert(0,section)
        for part in fields:
            if part=="photo":
                photo=st.file_uploader("Загрузить фото · JPG, PNG или WebP до 8 МБ",type=["jpg","jpeg","png","webp"],key=ns+"pic")
                if photo:
                    x=st.slider("Положение по горизонтали",0,100,50,key=ns+"x")
                    y=st.slider("Положение по вертикали",0,100,45,key=ns+"y")
                    z=st.slider("Приближение, %",100,250,100,key=ns+"z")
                    pic=crop(photo.getvalue(),x,y,z)
                    st.image(base64.b64decode(pic),width=160)
                elif pic and st.checkbox("Убрать фотографию",key=ns+"nop"):
                    pic=""
            elif part=="story":
                display=field("Имя и фамилия","display_name",70,str(name or ""))
                bio=st.text_area("Почему я здесь",old.get("story",""),height=170,max_chars=650,key=ns+"bio",
                    placeholder="Что привело меня в Агентство W? Что я хочу изменить и почему мне это важно?")
                bio=bio.strip()
            else:
                video=part=="video"
                label="видео" if video else "аудио"
                formats=["mp4","webm"] if video else ["mp3","wav","ogg","m4a"]
                rec=st.file_uploader("Загрузить "+label+" · до 30 МБ",type=formats,key=ns+part)
                if rec:
                    raw=rec.getvalue()
                    ext=media_type(rec.name,raw)
                    if ext not in formats:
                        return st.error("Выберите подходящий формат записи.")
                    uploads[part]=(raw,ext)
                elif paths[part] and st.checkbox("Убрать "+label,key=ns+"remove"+part):
                    paths[part]=""
        st.caption("Можно оставить обе записи. После загрузки проверьте предпросмотр и нажмите кнопку публикации внизу.")
        st.caption("Для публикации укажите только те контакты, которые готовы показать всем.")
        email=field("Электронная почта","email",150)
        tg=field("Telegram","tg",32).lstrip("@")
        wa=re.sub(r"[\s()-]","",field("WhatsApp с кодом страны","wa",16))
        with st.container(border=True):
            st.caption("ПРЕДПРОСМОТР · ВАС ПРИГЛАШАЕТ")
            if pic:
                st.markdown('<img alt="Портрет" style="border-radius:50%;border:2px solid #dcb464;width:144px;height:180px" src="data:image/jpeg;base64,'+pic+'">',unsafe_allow_html=True)
            st.subheader(html.escape(display))
            if bio:
                st.text(bio)
            for part,player in (("audio",st.audio),("video",st.video)):
                if part in uploads:
                    raw,ext=uploads[part]
                    player(raw,format=TYPES[ext])
                elif paths[part]:
                    src=signed_url(db.url,db.key,paths[part])
                    if src:
                        player(src,format=TYPES[paths[part].split(".")[-1]])
                    else:
                        st.warning("Предпросмотр записи временно недоступен.")
            st.text(" · ".join(v for v in [email,"@"+tg if tg else "",wa] if v))
        consent=st.checkbox("Разрешаю Агентству W открыто показывать моё имя, фото, рассказ, записи и выбранные контакты в журнале и форме встречи. У меня есть права на эти материалы. Снять визитку можно здесь в любой момент.",key=ns+"yes")
        st.caption("Обновление заменит предыдущую версию. После снятия уже открытые страницы и копии у читателей могут сохраниться.")
        publish=st.button("Обновить публикацию" if live else "Опубликовать визитку",type="primary",disabled=not consent,key=ns+"pub")
        draft=not live and st.button("Сохранить черновик",key=ns+"draft")
        if not (publish or draft):
            return
        if not 2<=len(display)<=70 or any(c in display for c in "<>[]"):
            return st.error("Проверьте имя и фамилию.")
        if tg and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}",tg):
            return st.error("Укажите имя Telegram без ссылки.")
        if email and not re.fullmatch(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}",email):
            return st.error("Проверьте адрес почты.")
        if wa and not re.fullmatch(r"\+[1-9]\d{7,14}",wa):
            return st.error("Начните номер с + и кода страны.")
        created=[]
        try:
            for part,(raw,ext) in uploads.items():
                paths[part]=db.upload(raw,ext)
                created.append(paths[part])
        except Exception:
            for path in created:
                db.remove_media(path)
            raise
        db.save(dict(display_name=display,portrait=pic,story=bio,email=email,tg=tg,wa=wa,
                     recording=paths["audio"],video_path=paths["video"],
                     published=bool(publish and consent),consent_at=datetime.now(timezone.utc).isoformat() if publish else None,
                     consent_version="journal-v1" if publish else None),old)
        done("Визитка опубликована. Откройте журнал по своей ссылке." if publish else "Черновик сохранён. Видите его только вы.")
    except (ValueError,OSError,Image.DecompressionBombError) as ex:
        if isinstance(ex,requests.RequestException):
            st.error("Не удалось подтвердить операцию. Обновите профиль и проверьте состояние визитки.")
        else:
            st.error("Проверьте формат и размер файла. Фото до 8 МБ и 24 Мп, запись до 30 МБ.")
    except Exception:
        st.error("Редактор временно недоступен или данные изменились. Обновите профиль и проверьте результат.")
