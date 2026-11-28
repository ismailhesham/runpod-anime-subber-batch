# runpod-anime-subber-batch — أداة الدفعات

دفعات تصل إلى 24 حلقة في المرة (ويمكن اختيار أقل): تحميل، ترجمة جاهزة من miraianime (أو DeepSeek لو مفيش)، حرق، رفع على سيرفرات المشاهدة والتحميل، مسح الدفعة، وتقف لحد ما تدوس الدفعة التالية.

الريبو ده مستقل تماماً. مفيش أي ربط بينه وبين أداة تانية.

## أول مرة على بود جديد (في الـ Web Terminal)
```
cd /workspace && git clone https://github.com/ismailhesham/runpod-anime-subber-batch.git && cd runpod-anime-subber-batch && bash setup.sh
```
عند التشغيل هيسألك في التيرمينال عن **اسم المستخدم وكلمة السر** بتوع Cloudflare Worker عشان يسحب كل المفاتيح تلقائياً قبل ما الواجهة تفتح.

## تحديث وإعادة تشغيل
```
cd /workspace/runpod-anime-subber-batch && git fetch origin && git reset --hard origin/main && bash run.sh
```
ولسحب أو تحديث المفاتيح من جديد في أي وقت:
```
bash run.sh --keys
# أو مباشر:
python3 vault_cli.py --pull
```
بعدها افتح الواجهة من RunPod: Connect ← HTTP Service (بورت 7860).

المفاتيح مش في الريبو: بتتسحب أوتوماتيك من Cloudflare Worker (`cloudflare_vault_worker.js`) وتتحفظ محلياً في `/workspace/subber_secrets.json` (وممكن برضه تعدّلها من الواجهة).
