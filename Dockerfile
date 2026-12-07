FROM public.ecr.aws/lambda/python:3.13

ARG GARCH_MODEL_FILE

COPY requirements-lambda.txt ${LAMBDA_TASK_ROOT}/requirements-lambda.txt
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements-lambda.txt \
    --target ${LAMBDA_TASK_ROOT}

COPY lambda_function.py ${LAMBDA_TASK_ROOT}/lambda_function.py
COPY main.py ${LAMBDA_TASK_ROOT}/main.py
COPY config.py ${LAMBDA_TASK_ROOT}/config.py
COPY kis_client.py ${LAMBDA_TASK_ROOT}/kis_client.py
COPY market_observations.py ${LAMBDA_TASK_ROOT}/market_observations.py
RUN mkdir -p ${LAMBDA_TASK_ROOT}/garch
COPY garch_kalman_rebanalcer/models.py \
    garch_kalman_rebanalcer/garch_student_t.py \
    garch_kalman_rebanalcer/kalman.py \
garch_kalman_rebanalcer/market_data.py \
    garch_kalman_rebanalcer/trainer.py \
    garch_kalman_rebanalcer/model_store.py \
    garch_kalman_rebanalcer/portfolio.py \
    ${LAMBDA_TASK_ROOT}/garch/
COPY ${GARCH_MODEL_FILE} ${LAMBDA_TASK_ROOT}/trained_models.json

CMD ["lambda_function.lambda_handler"]
